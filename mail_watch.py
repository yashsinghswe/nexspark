"""Email connect: read the user's inbox over IMAP (app password) and spot replies about jobs they applied to.

Only emails that look like they are about an applied job are passed to the AI, and only their sender,
subject, date and a short snippet are kept. Nothing changes a job's status here: each finding becomes an
alert the user confirms or dismisses in the app.
"""
import email
import imaplib
import json
import re
import time
import uuid
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

from store import seal, unseal

HOSTS = {"gmail.com": "imap.gmail.com", "googlemail.com": "imap.gmail.com",
         "outlook.com": "outlook.office365.com", "hotmail.com": "outlook.office365.com", "live.com": "outlook.office365.com",
         "msn.com": "outlook.office365.com", "yahoo.com": "imap.mail.yahoo.com", "yahoo.co.in": "imap.mail.yahoo.com",
         "ymail.com": "imap.mail.yahoo.com", "icloud.com": "imap.mail.me.com", "me.com": "imap.mail.me.com",
         "zoho.com": "imap.zoho.com", "zohomail.in": "imap.zoho.in", "aol.com": "imap.aol.com"}
FIRST_DAYS = 30      # how far back the first check looks
MAX_PER_CHECK = 300  # emails read per check, newest first on the first run
EVERY = 20 * 60      # seconds between automatic checks
STATUS_FOR = {"rejection": "rejected", "interview": "interview", "assessment": "interview"}
SUFFIX = re.compile(r"\b(private|pvt|limited|ltd|llp|inc|llc|corp|corporation|co|company|technologies|technology|"
                    r"tech|solutions|services|software|labs|systems|group|global|india|consulting|ai)\b\.?", re.I)
ALERT_SENDERS = re.compile(r"jobalert|job-alert|jobs-listings|jobs-noreply@linkedin|newsletter|digest|"
                           r"notifications?@|marketing|promo", re.I)

CLASSIFY_SYS = """You read one email for a job seeker and decide what it says about one job they applied to.
Return JSON only: {"about_job": true|false, "kind": "rejection"|"interview"|"assessment"|"received"|"offer"|"other", "summary": "<one short sentence>", "deadline": "<the date or time by which the person must act, or empty>", "due": "<that deadline as YYYY-MM-DD, or empty>", "event_at": "<start of a scheduled interview or test as YYYY-MM-DDTHH:MM+HH:MM (with the UTC offset the email gives), or empty>"}
- about_job: true only if the email is clearly about THIS application (this company, and this role or an application they made).
  Job alerts, newsletters, recommendations of other jobs, and marketing are false.
- rejection: they will not move forward. interview: they invite the person to an interview or call, or to schedule one.
  assessment: a test, assignment or coding challenge. received: they only confirm the application arrived. offer: a job offer.
- summary: plain words, no names of people, max 20 words.
- deadline: only when the email asks the person to do something (finish an assessment, book or confirm an interview slot,
  reply, send documents) by a stated date or time, or within a stated period ("within 48 hours"). Otherwise "".
  Always write it as a calendar date like "Dec 21" or "Dec 21, 11:59 PM": turn "tomorrow" or "within 7 days" into
  a date counted from the email's date."""


def host_for(addr, given=""):
    return (given or "").strip() or HOSTS.get(addr.rsplit("@", 1)[-1].lower(), "")


def _file(home):
    return home / "mailconn.json"


def load(home):
    try:
        return json.loads(_file(home).read_text())
    except Exception:
        return None


def save(home, c):
    _file(home).write_text(json.dumps(c))


def public(home):
    c = load(home)
    if not c:
        return {"connected": False}
    return {"connected": True, "email": c["email"], "host": c["host"], "last_check": c.get("last_check"),
            "error": c.get("error"), "found": c.get("found", 0)}


def _login(addr, pw, host):
    m = imaplib.IMAP4_SSL(host, 993, timeout=30)
    m.login(addr, pw)
    return m


def test_login(addr, pw, host):
    """'' when the login works, else a message for the user."""
    try:
        m = _login(addr, pw, host)
        m.logout()
        return ""
    except imaplib.IMAP4.error:
        return "Couldn’t sign in. Check the email address and app password."
    except Exception:
        return "Couldn’t reach the mail server. Check the server name or try again."


def connect_mail(home, addr, pw, host):
    save(home, {"email": addr, "pw": seal(pw), "host": host, "last_uid": 0, "uidvalidity": None,
                "last_check": None, "error": None, "found": 0})


def disconnect(home):
    _file(home).unlink(missing_ok=True)


# ---------- alerts ----------
def alerts(home):
    try:
        return json.loads((home / "alerts.json").read_text())
    except Exception:
        return []


def save_alerts(home, items):
    (home / "alerts.json").write_text(json.dumps(items[-300:]))


# ---------- matching ----------
def _dec(s):
    try:
        return str(make_header(decode_header(s or "")))
    except Exception:
        return s or ""


def _text(msg, keep_lines=False):
    parts = msg.walk() if msg.is_multipart() else [msg]
    plain = html = ""
    for p in parts:
        ct = p.get_content_type()
        if ct not in ("text/plain", "text/html") or p.get_filename():
            continue
        try:
            t = p.get_payload(decode=True).decode(p.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        if ct == "text/plain" and not plain:
            plain = t
        elif ct == "text/html" and not html:
            html = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", t)
            html = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h[1-6]|table)>", "\n", html)
            html = re.sub(r"(?i)<li[^>]*>", "\n• ", html)
            html = re.sub(r"<[^>]+>", " ", html)
    t = plain or html
    t = __import__("html").unescape(re.sub(r"&nbsp;|&#160;", " ", t))
    if not keep_lines:
        return re.sub(r"\s+", " ", t).strip()
    lines = [re.sub(r"[ \t\u200c\u00a0]+", " ", l).strip() for l in t.replace("\r", "").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _event(v):
    """A scheduled start time as epoch seconds, or 0."""
    from datetime import datetime, timezone, timedelta
    try:
        d = datetime.fromisoformat(str(v or "").strip().replace("Z", "+00:00"))
        if not d.tzinfo:
            d = d.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))  # no offset given: assume India time
        return int(d.timestamp())
    except Exception:
        return 0


REMIND_BEFORE = 15 * 60


def due_reminders(home):
    """Alerts whose reminder should go out now. Marks them sent."""
    now, out, items = time.time(), [], alerts(home)
    for a in items:
        r, t = a.get("remind"), a.get("event_at") or 0
        if r and not r.get("sent") and t and t - REMIND_BEFORE <= now < t + 300:
            r["sent"] = now
            out.append(a)
    if out:
        save_alerts(home, items)
    return out


def _key(company):
    k = SUFFIX.sub(" ", (company or "").lower())
    k = re.sub(r"[^a-z0-9 ]", " ", k)
    return re.sub(r"\s+", " ", k).strip()


def _match(jobs, frm_name, frm_addr, subject, body):
    """Applied jobs this email seems to be about (best first)."""
    dom = frm_addr.rsplit("@", 1)[-1].lower().replace("-", "")
    head = f"{frm_name} {subject}".lower()
    low = body[:6000].lower()
    hits = []
    for j in jobs:
        k = _key(j["company"])
        if len(k) < 3:
            continue
        flat = k.replace(" ", "")
        title = (j["title"] or "").lower()
        score = 0
        if len(flat) >= 4 and flat in dom:
            score += 3
        if re.search(r"\b" + re.escape(k) + r"\b", head):
            score += 2
        if re.search(r"\b" + re.escape(k) + r"\b", low):
            score += 1
            if title and title[:40] in low:
                score += 1
        # a distinctive job title in the subject or body counts too: recruiters often write from
        # another company's domain (a parent company, a hiring platform) and never name the listing's company
        if len(title) >= 18 and len(title.split()) >= 3 and (title in head or title in low[:3000]):
            score += 2
        if score >= 2:
            hits.append((score, j))
    hits.sort(key=lambda x: -x[0])
    if len({_key(j["company"]) for _, j in hits}) > 2:
        return []  # many companies named: a job alert or digest, not a reply
    return [j for _, j in hits[:1]]


def check(home, db, router, log=print):
    """Read new mail once. Returns the number of new alerts."""
    c = load(home)
    if not c:
        return 0
    c["last_check"] = time.time()
    save(home, c)
    try:
        m = _login(c["email"], unseal(c["pw"]), c["host"])
    except Exception as e:
        c["error"] = "Couldn’t sign in to your email. Reconnect it with a new app password." if isinstance(e, imaplib.IMAP4.error) \
            else "Couldn’t reach your mail server. We’ll try again soon."
        save(home, c)
        return 0
    new = 0
    try:
        typ, data = m.select("INBOX", readonly=True)
        uv = m.response("UIDVALIDITY")[1][0]
        uv = uv.decode() if isinstance(uv, bytes) else str(uv)
        if c.get("uidvalidity") != uv:
            c["uidvalidity"], c["last_uid"] = uv, 0
        if c["last_uid"]:
            typ, data = m.uid("search", None, f"UID {int(c['last_uid']) + 1}:*")
        else:
            since = time.strftime("%d-%b-%Y", time.gmtime(time.time() - FIRST_DAYS * 86400))
            typ, data = m.uid("search", None, f"SINCE {since}")
        uids = [int(x) for x in (data[0] or b"").split() if int(x) > int(c["last_uid"] or 0)]
        uids = sorted(uids)[-MAX_PER_CHECK:]
        jobs = [{"id": r[0], "title": r[1], "company": r[2], "status": r[3], "applied_on": r[4]} for r in db.execute(
            "select id,title,company,status,applied_on from jobs where status in ('applied','interview') and coalesce(archived,0)=0")]
        items = alerts(home)
        seen = {a.get("mid") for a in items}
        if not jobs:
            c["last_uid"] = max([int(c["last_uid"] or 0)] + uids)
            uids = []
        raws = {}
        for i in range(0, len(uids), 50):  # fetch in batches: one round trip per 50 emails
            chunk = uids[i:i + 50]
            typ, data = m.uid("fetch", ",".join(map(str, chunk)), "(UID BODY.PEEK[]<0.60000>)")
            for x in data:
                if isinstance(x, tuple):
                    mu = re.search(rb"UID (\d+)", x[0])
                    if mu:
                        raws[int(mu.group(1))] = x[1]
        for uid in uids:
            c["last_uid"] = max(int(c["last_uid"] or 0), uid)
            raw = raws.get(uid)
            if not raw:
                continue
            msg = email.message_from_bytes(raw)
            mid = (msg.get("Message-ID") or f"uid{uv}:{uid}").strip()
            if mid in seen:
                continue
            frm_name, frm_addr = parseaddr(_dec(msg.get("From")))
            if ALERT_SENDERS.search(frm_addr):
                continue
            subject = _dec(msg.get("Subject"))
            body = _text(msg)
            hit = _match(jobs, frm_name, frm_addr, subject, body)
            if not hit:
                continue
            j = hit[0]
            try:
                when = parsedate_to_datetime(msg.get("Date")).strftime("%Y-%m-%d")
            except Exception:
                when = time.strftime("%Y-%m-%d")
            if j.get("applied_on") and when < j["applied_on"]:
                continue  # older than the application
            try:
                r = router.json("fast", CLASSIFY_SYS,
                                f"Job: {j['title']} at {j['company']}\nFrom: {frm_name} <{frm_addr}>\nSubject: {subject}\nEmail date: {when}\n\n{body[:3500]}",
                                300)
            except Exception as e:
                log(f"mail classify: {e}")
                c["last_uid"] = uid - 1  # retry this one next time
                break
            if not isinstance(r, dict) or not r.get("about_job"):
                continue
            kind = r.get("kind") if r.get("kind") in ("rejection", "interview", "assessment", "received", "offer", "other") else "other"
            if kind in ("received", "other"):
                continue
            status = STATUS_FOR.get(kind)
            for x in items:  # a reminder replaces the earlier alert of the same kind for the same job
                if x["jid"] == j["id"] and x["kind"] == kind and x["state"] == "new" and x.get("date", "") <= when:
                    x["state"] = "replaced"
            items.append({"id": uuid.uuid4().hex[:12], "mid": mid, "jid": j["id"], "kind": kind, "status": status,
                          "from": frm_name or frm_addr, "subject": subject[:200], "date": when,
                          "snippet": body[:220], "body": _text(msg, True)[:4000], "summary": str(r.get("summary") or "")[:200], "deadline": "" if kind == "rejection" else str(r.get("deadline") or "")[:80], "due": "" if kind == "rejection" else str(r.get("due") or "")[:10], "event_at": _event(r.get("event_at")),
                          "created": time.time(), "state": "new"})
            seen.add(mid)
            new += 1
        save_alerts(home, items)
        c["error"] = None
        c["found"] = int(c.get("found", 0)) + new
    except Exception as e:
        log(f"mail check: {e}")
        c["error"] = "Couldn’t read your inbox. We’ll try again soon."
    finally:
        try:
            m.logout()
        except Exception:
            pass
        save(home, c)
    return new


def due(home):
    c = load(home)
    return bool(c) and time.time() - (c.get("last_check") or 0) >= EVERY
