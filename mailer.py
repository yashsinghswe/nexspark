import html
"""Sends invite emails over SMTP. Works with any provider (Gmail app password, Resend, Brevo, SendGrid, ...).

Settings come from the admin's Email section in the app (stored in app.db, password encrypted), or from
environment variables SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM if those are set."""
import json, os, smtplib, ssl
from email.message import EmailMessage
from email.utils import parseaddr

from store import seal, unseal

FIELDS = ("host", "port", "user", "password", "sender")
LOGO = (os.environ.get("PUBLIC_URL") or "https://app.nexspark.in").rstrip("/") + "/static/email-logo.png"
HEADER = (f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:0 0 24px"><tr>'
          f'<td style="vertical-align:middle"><img src="{LOGO}" width="36" height="36" alt="nexSpark" style="display:block;border-radius:9px"></td>'
          f'<td style="vertical-align:middle;padding-left:10px;font-size:20px;font-weight:650;letter-spacing:-.02em;color:#111">'
          f'<span style="color:#e5212e">nex</span>Spark</td></tr></table>')


def _db():
    import accounts
    d = accounts.db()
    d.execute("create table if not exists app_settings(k text primary key, v text)")
    return d


def get_settings():
    if os.environ.get("SMTP_HOST"):
        return {"host": os.environ["SMTP_HOST"], "port": int(os.environ.get("SMTP_PORT", "587")),
                "user": os.environ.get("SMTP_USER", ""), "password": os.environ.get("SMTP_PASSWORD", ""),
                "sender": os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER", ""), "from_env": True}
    r = _db().execute("select v from app_settings where k='smtp'").fetchone()
    s = json.loads(r[0]) if r else {}
    if s.get("password"):
        s["password"] = unseal(s["password"])
    return s


def save_settings(new):
    old = get_settings()
    s = {k: new.get(k, old.get(k, "")) for k in FIELDS}
    if not new.get("password"):
        s["password"] = old.get("password", "")  # blank field keeps the saved password
    s["port"] = int(s.get("port") or 587)
    d = _db()
    d.execute("insert or replace into app_settings values('smtp',?)", (json.dumps({**s, "password": seal(s["password"])}),))
    d.commit()


def public_settings():
    s = get_settings()
    return {"host": s.get("host", ""), "port": s.get("port", 587), "user": s.get("user", ""),
            "sender": s.get("sender", ""), "password_set": bool(s.get("password")),
            "from_env": bool(s.get("from_env")), "configured": configured()}


def configured():
    return bool(get_settings().get("host"))


def _send(m):
    s = get_settings()
    host, port = s["host"], int(s.get("port") or 587)
    m["From"] = s.get("sender") or s.get("user")
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as c:
            if s.get("user"): c.login(s["user"], s.get("password", ""))
            c.send_message(m)
    else:
        with smtplib.SMTP(host, port, timeout=20) as c:
            c.starttls(context=ctx)
            if s.get("user"): c.login(s["user"], s.get("password", ""))
            c.send_message(m)


def send_test(to):
    m = EmailMessage()
    m["Subject"], m["To"] = "nexSpark test email", to
    m.set_content("Email is connected. Invites from nexSpark will be sent from this address.")
    _send(m)


def send_invite(to, link, inviter, shared=False):
    if "@" not in parseaddr(to)[1]:
        raise ValueError("Not a valid email address")
    m = EmailMessage()
    m["Subject"] = f"{inviter} invited you to nexSpark"
    m["To"] = to
    m.set_content(f"""Hi,

{inviter} has invited you to nexSpark. It searches job boards, scores each role against your resume,
and writes a tailored resume for the best matches. You review everything and apply yourself.

Create your account here (the link works once and expires in 7 days):
{link}

""" + ("{inviter} has already set up the AI and job search for you, so all you need is your resume (PDF or Word).\n".format(inviter=inviter) if shared
       else "You'll need your resume (PDF or Word) and an AI key (Gemini and Groq offer free keys).\n"))
    m.add_alternative(f"""<div style="font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text','Helvetica Neue',Arial,sans-serif;max-width:520px;margin:auto;color:#111">{HEADER}
<h2 style="margin:0 0 12px">You're invited to nexSpark</h2>
<p>{inviter} has invited you to nexSpark. It searches job boards, scores each role against your resume,
and writes a tailored resume for the best matches. You review everything and apply yourself.</p>
<p style="margin:28px 0"><a href="{link}" style="background:#e5212e;color:#fff;padding:12px 24px;border-radius:999px;text-decoration:none;font-weight:600">Create your account</a></p>
<p style="color:#6b7280;font-size:13px">The link works once and expires in 7 days. """ + (
        f"{inviter} has already set up the AI and job search for you, so all you need is your resume (PDF or Word)." if shared
        else "You'll need your resume (PDF or Word) and an AI key (Gemini and Groq offer free keys).") + """</p></div>""", subtype="html")
    _send(m)


def send_reset(to, name, link, minutes):
    m = EmailMessage()
    m["Subject"] = "Reset your nexSpark password"
    m["To"] = to
    m.set_content(f"""Hi {name},

Someone asked to reset the password for your nexSpark account. If it was you, choose a new password here
(the link works once and expires in {minutes} minutes):
{link}

If you didn't ask for this, you can ignore this email. Your password won't change.
""")
    m.add_alternative(f"""<div style="font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text','Helvetica Neue',Arial,sans-serif;max-width:520px;margin:auto;color:#111">{HEADER}
<h2 style="margin:0 0 12px">Reset your password</h2>
<p>Hi {name}, someone asked to reset the password for your nexSpark account. If it was you, choose a new one below.</p>
<p style="margin:28px 0"><a href="{link}" style="background:#e5212e;color:#fff;padding:12px 24px;border-radius:999px;text-decoration:none;font-weight:600">Choose a new password</a></p>
<p style="color:#6b7280;font-size:13px">The link works once and expires in {minutes} minutes. If you didn't ask for this, ignore this email. Your password won't change.</p></div>""", subtype="html")
    _send(m)


def send_access_request(to, name, email, link, reason, resume=None):
    m = EmailMessage()
    m["Subject"] = f"Access request: {name}"
    m["To"] = to
    m["Reply-To"] = email
    m.set_content(f"""New request for nexSpark access.

Name: {name}
Email: {email}
LinkedIn / portfolio: {link or '-'}

About their job search:
{reason}

Their resume is attached.

Reply to this email to answer them. Invite them from Settings > Users if you approve.
""")
    if resume:
        data = resume.read_bytes()
        sub = {"pdf": ("application", "pdf"), "doc": ("application", "msword"),
               "docx": ("application", "vnd.openxmlformats-officedocument.wordprocessingml.document")}[resume.suffix[1:].lower()]
        m.add_attachment(data, maintype=sub[0], subtype=sub[1], filename=resume.name.split("_", 2)[-1])
    _send(m)


FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI','Helvetica Neue',Arial,sans-serif"


def _layout(heading, intro, body, cta, link, footer):
    """One clean card: heading, short intro, content, one button, small footer."""
    return f"""<div style="background:#f4f4f5;padding:32px 12px;font-family:{FONT}">
<div style="max-width:560px;margin:auto;background:#ffffff;border-radius:16px;padding:32px 28px;color:#18181b">{HEADER}
<h1 style="margin:0 0 10px;font-size:22px;line-height:1.3;font-weight:700;color:#18181b">{heading}</h1>
<p style="margin:0 0 22px;font-size:15px;line-height:1.6;color:#3f3f46">{intro}</p>
{body}
<p style="margin:28px 0 4px"><a href="{link}" style="display:inline-block;background:#e5212e;color:#ffffff;padding:13px 26px;border-radius:999px;text-decoration:none;font-weight:600;font-size:15px">{cta}</a></p>
</div>
<p style="max-width:560px;margin:16px auto 0;font-size:12px;line-height:1.6;color:#71717a;text-align:center">{footer}</p>
</div>"""


def _band(score):
    s = int(score or 0)
    return ("Strong Match", "#047857", "#ecfdf5") if s >= 85 else ("Good Match", "#1d4ed8", "#eff6ff") if s >= 70 else ("Possible Match", "#52525b", "#f4f4f5")


def _job_cards(jobs, limit):
    rows = []
    for j in jobs[:limit]:
        label, fg, bg = _band(j.get("score"))
        where = " · ".join(html.escape(x) for x in (j.get("company") or "", j.get("location") or "") if x)
        rows.append(f"""<tr><td style="padding:14px 0;border-top:1px solid #e4e4e7">
<div style="font-size:15px;font-weight:600;color:#18181b;line-height:1.4">{html.escape(j.get("title") or "")}</div>
<div style="font-size:13px;color:#71717a;margin-top:3px;line-height:1.5">{where}</div></td>
<td style="padding:14px 0 14px 14px;border-top:1px solid #e4e4e7;text-align:right;vertical-align:top;white-space:nowrap">
<div style="font-size:20px;font-weight:700;color:{fg};line-height:1">{int(j.get("score") or 0)}</div>
<div style="display:inline-block;margin-top:6px;font-size:11px;font-weight:600;color:{fg};background:{bg};padding:3px 8px;border-radius:999px">{label}</div></td></tr>""")
    return f'<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-bottom:1px solid #e4e4e7">{"".join(rows)}</table>'


def _stats(items):
    cells = [f"""<td style="width:32%;padding:14px 8px;text-align:center;background:#fafafa;border:1px solid #e4e4e7;border-radius:12px">
<div style="font-size:22px;font-weight:700;color:#18181b">{v}</div><div style="font-size:12px;color:#71717a;margin-top:4px">{k}</div></td>"""
             for k, v in items]
    return f'<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;margin:0 0 22px"><tr>{"<td style='width:8px'></td>".join(cells)}</tr></table>'


def _plural(n, word, many=None):
    return f"{n} {word if n == 1 else (many or word + 's')}"


def send_schedule_done(to, name, link, error, found, passed, ready, jobs=None):
    m = EmailMessage()
    m["To"] = to
    first = html.escape((name or "there").split()[0])
    found, passed, ready = int(found or 0), int(passed or 0), int(ready or 0)
    foot = "You get this email because you scheduled a search in nexSpark. Change your email settings in Settings &gt; Account."
    if error:
        m["Subject"] = "Your scheduled search stopped early"
        text = (f"Hi {first},\n\nYour scheduled search stopped before it finished. Everything it found so far is saved, "
                f"and running it again picks up where it left off.\n\nOpen nexSpark: {link}\n")
        body = ""
        heading, intro, cta = ("Your search stopped early",
                               f"Hi {first}, your scheduled search stopped before it finished. Everything it found so far is saved, "
                               "and running it again picks up where it left off.", "Open nexSpark")
    else:
        m["Subject"] = (f"{_plural(ready, 'new match', 'new matches')} ready to review" if ready
                        else "Your scheduled search is done")
        heading = f"{_plural(ready, 'job')} ready for you" if ready else "No new matches this time"
        intro = (f"Hi {first}, your scheduled search has finished. Here are the best roles it found for you."
                 if ready and jobs else
                 f"Hi {first}, your scheduled search has finished." + (" Your new matches are waiting in nexSpark." if ready else
                                                                     " Nothing new matched your resume well enough this time. We'll keep looking."))
        body = _stats([("Postings found", found), ("Passed your filters", passed), ("Ready to review", ready)])
        if ready and jobs:
            body += _job_cards(jobs, 5)
            if ready > min(5, len(jobs)):
                body += f'<p style="margin:12px 0 0;font-size:13px;color:#71717a">Plus {ready - min(5, len(jobs))} more in nexSpark.</p>'
        cta = "Review Your Matches" if ready else "Open nexSpark"
        lines = "\n".join(f"- {j.get('title')} at {j.get('company')} (fit {j.get('score')})" for j in (jobs or [])[:5])
        text = (f"Hi {first},\n\nYour scheduled search has finished.\n\nPostings found: {found}\nPassed your filters: {passed}\n"
                f"Ready to review: {ready}\n" + (f"\nTop matches:\n{lines}\n" if lines else "") + f"\nOpen nexSpark: {link}\n")
    m.set_content(text)
    m.add_alternative(_layout(heading, intro, body, cta, link, foot), subtype="html")
    _send(m)


def send_reminder(to, name, link, title, company, a):
    from datetime import datetime, timezone, timedelta
    at = datetime.fromtimestamp(a["event_at"], timezone(timedelta(hours=5, minutes=30))).strftime("%a %d %b, %I:%M %p IST")
    first = html.escape((name or "there").split()[0])
    what = "interview" if a.get("kind") == "interview" else "assessment"
    m = EmailMessage()
    m["To"] = to
    m["Subject"] = f"Starts in 15 minutes: your {what}" + (f" with {company}" if company else "")
    role = html.escape(f"{title} at {company}" if title else company)
    body = (f'<div style="border:1px solid #e4e4e7;border-radius:12px;padding:16px 18px">'
            f'<div style="font-size:16px;font-weight:600;color:#18181b">{role}</div>'
            f'<div style="margin-top:6px;font-size:14px;color:#3f3f46">{html.escape(at)}</div>'
            f'<div style="margin-top:10px;font-size:13px;color:#71717a">{html.escape(a.get("subject") or "")}</div></div>')
    m.set_content(f"Hi {first},\n\nYour {what} for {title} at {company} starts at {at}.\n"
                  f"Email: {a.get('subject') or ''}\n\nOpen nexSpark: {link}\n")
    m.add_alternative(_layout(f"Your {what} starts in 15 minutes", f"Hi {first}, here are the details.", body,
                              "Open nexSpark", link, "You get this because you set a reminder on this notification in nexSpark."),
                      subtype="html")
    _send(m)


def send_digest(to, name, link, jobs):
    m = EmailMessage()
    m["To"] = to
    n = len(jobs)
    first = html.escape((name or "there").split()[0])
    strong = sum(1 for j in jobs if int(j.get("score") or 0) >= 85)
    m["Subject"] = f"Your daily matches: {_plural(n, 'new role')}" + (f", {strong} strong" if strong else "")
    heading = f"{_plural(n, 'new match', 'new matches')} today"
    intro = (f"Hi {first}, here are the roles that best fit your resume since your last update"
             + (f", including {_plural(strong, 'strong match', 'strong matches')}." if strong else "."))
    body = _job_cards(jobs, 10)
    if n > 10:
        body += f'<p style="margin:12px 0 0;font-size:13px;color:#71717a">Plus {n - 10} more in nexSpark.</p>'
    lines = "\n".join(f"- {j['title']} at {j['company']} (fit {j['score']})" + (f", {j['location']}" if j.get("location") else "")
                      for j in jobs[:10])
    m.set_content(f"Hi {first},\n\nHere are your new matches since your last update:\n\n{lines}\n"
                  + (f"\nPlus {n - 10} more.\n" if n > 10 else "") + f"\nReview them in nexSpark: {link}\n")
    m.add_alternative(_layout(heading, intro, body, "Review Your Matches", link,
                              "You get this daily digest because you turned it on in nexSpark. "
                              "Turn it off or change the time in Settings &gt; Account."), subtype="html")
    _send(m)
