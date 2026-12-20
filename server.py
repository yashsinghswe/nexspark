"""nexSpark web server: multi-user, invite-only.

Local:       python server.py                       (http://127.0.0.1:8765)
Production:  gunicorn -w 1 --threads 8 --timeout 300 -b 0.0.0.0:$PORT server:app
First admin: python manage.py invite you@example.com --admin   (prints a sign-up link)

Each user's data lives in DATA/users/<id>/ and every request only touches the logged-in user's folder.
Searches run as a separate process per user (pipeline.py with JOBAGENT_HOME set), so runs never mix."""
import json, os, re, secrets, shutil, signal, subprocess, sys, threading, time, webbrowser
from pathlib import Path

import yaml
from flask import Flask, abort, g, jsonify, redirect, request, send_file, send_from_directory, session

import accounts
import mailer
import mail_watch
import facts as facts_mod
import resume_import as ri
from router import AllBusy, Router
from store import CODE, add_key as store_add_key, connect, encrypt_existing, get_keys, load_apify, save_apify as store_save_apify

app = Flask(__name__, static_folder="static")


def _secret():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    f = accounts.DATA / "secret_key"
    accounts.DATA.mkdir(parents=True, exist_ok=True)
    if not f.exists():
        f.write_text(secrets.token_hex(32))
        os.chmod(f, 0o600)
    return f.read_text().strip()


app.secret_key = _secret()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
                  PERMANENT_SESSION_LIFETIME=14 * 86400, MAX_CONTENT_LENGTH=8 * 1024 * 1024)
MAX_RUNS = int(os.environ.get("MAX_CONCURRENT_RUNS", "3"))
PROCS = {}  # user id -> running search process
FAILS = {}  # ip -> recent failed login times
for _u in accounts.list_users():  # encrypt any keys saved before encryption existed
    if (accounts.user_home(_u["id"]) / "state.db").exists():
        encrypt_existing(connect(accounts.user_home(_u["id"]) / "state.db"))
TEMPLATE_URLS = {p.get("base_url") for p in
                 (yaml.safe_load((CODE / "templates" / "config.yaml").read_text()).get("providers") or {}).values()}


# ---------------- auth ----------------
PUBLIC = ("/privacy", "/terms", "/login", "/api/login", "/api/invite/accept", "/healthz", "/api/forgot", "/api/reset", "/contact", "/api/request-access")


@app.before_request
def guard():
    p = request.path
    # JSON APIs only accept requests made by our own page (blocks cross-site form posts)
    if request.method != "GET" and p.startswith("/api/") and request.headers.get("X-Requested-With") != "jobagent":
        abort(403)
    if p in PUBLIC or p.startswith(("/invite/", "/api/invite/", "/reset/", "/api/reset/", "/static/")):
        return
    uid = session.get("uid")
    g.user = accounts.get_user(uid) if uid else None
    if g.user and session.get("pv", 0) != accounts.pw_ver(uid):  # password changed elsewhere: sign this device out
        g.user = None
    if not g.user:
        session.clear()
        if p == "/":  # the product's own address goes to sign-in; elsewhere (nexspark.in, local) show the landing page
            if request.host.split(":")[0].startswith("app."):
                return redirect("/login")
            return send_from_directory("static", "landing.html")
        return (jsonify(error="login required"), 401) if p.startswith("/api/") else redirect("/login")


def admin_only():
    if not g.user["is_admin"]:
        abort(403)


# ---------------- activity log ----------------
def _ip():
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()


def _job_title(uid, jid):
    try:
        r = connect(accounts.user_home(uid) / "state.db").execute("select title, company from jobs where id=?", (jid,)).fetchone()
        return f"{r[0]} at {r[1]}" if r else jid
    except Exception:
        return jid


def _user_label(uid):
    u = next((x for x in accounts.list_users() if x["id"] == uid), None)
    return u["email"] if u else f"user {uid}"


def _describe():
    """(kind, action, detail) for the request just handled, or None if it isn't worth logging."""
    ep, b, va = request.endpoint, (request.get_json(silent=True) or {}), request.view_args or {}
    uid = getattr(g, "user", None) and g.user["id"]
    if request.method == "GET":
        if ep == "resume":
            return "jobs", "Downloaded tailored resume", _job_title(uid, va.get("jid"))
        return None
    m = {
        "logout": ("account", "Logged out", ""),
        "invite_accept": ("account", "Created account from invite", ""),
        "onboarded": ("account", "Finished setup guide" if b.get("done", True) else "Reopened setup guide", ""),
        "setup_prefs_save": ("settings", "Answered setup questions", ", ".join((b.get("titles") or [])[:3])),
        "add_key": ("keys", "Added AI key", str(b.get("provider", ""))),
        "del_key": ("keys", "Removed AI key", ""),
        "test_key": ("keys", "Tested AI key", str(b.get("provider") or "")),
        "set_token": ("keys", "Saved Apify token", ""),
        "apify_remove": ("keys", "Removed Apify token", ""),
        "apify_test": ("keys", "Tested Apify keys", ""),
        "rename_key": ("keys", "Renamed a key", str(b.get("label") or "")),
        "facts_save": ("resume", "Answered a skill question", f"{b.get('skill', '')}: {b.get('level', '')}"),
        "retailor": ("resume", "Rewrote a resume with AI", _job_title(uid, va.get("jid"))),
        "settings": ("settings", "Saved job preferences", ", ".join((b.get("searchQueries") or [])[:4])),
        "run": ("search", "Started a preview" if b.get("dry") else "Started a search", f"up to {b.get('max_jobs') or 'default'} jobs"),
        "stop_run": ("search", "Stopped a search", ""),
        "mark": ("jobs", f"Marked job as {b.get('status')}", _job_title(uid, va.get("jid"))),
        "archive": ("jobs", ("Archived " if b.get("archived", True) else "Restored ") +
                    (f"{len(b.get('ids') or [])} jobs" if len(b.get("ids") or []) != 1 else "a job"),
                    _job_title(uid, (b.get("ids") or [None])[0]) if len(b.get("ids") or []) == 1 else ""),
        "resume_upload": ("resume", "Uploaded resume", (request.files.get("file").filename if request.files.get("file") else "")),
        "edit_file": ("resume" if va.get("name") == "resume" else "settings",
                      {"resume": "Edited resume", "answers": "Saved screening answers", "config": "Saved settings"}.get(va.get("name"), "Saved"), ""),
        "admin_invite": ("admin", "Created invite link" if not b.get("email") or b.get("link_only") else "Sent invite",
                         (b.get("email") or "any email") + (" · shares " + " + ".join(x for x, y in (("AI keys", b.get("share_ai")), ("Apify", b.get("share_apify"))) if y) if b.get("share_ai") or b.get("share_apify") else "") + (" · admin" if b.get("admin") else "")),
        "admin_revoke": ("admin", "Revoked invite", ""),
        "admin_sharing": ("admin", "Changed key sharing", f"{_user_label(va.get('uid'))}: AI {'on' if b.get('share_ai') else 'off'}, Apify {'on' if b.get('share_apify') else 'off'}"),
        "admin_active": ("admin", "Re-enabled account" if b.get("active") else "Disabled account", _user_label(va.get("uid"))),
        "admin_role": ("admin", "Made admin" if b.get("admin") else "Removed admin rights", _user_label(va.get("uid"))),
        "admin_delete": ("admin", "Deleted account", str(b.get("confirm_email", ""))),
        "admin_email": ("admin", "Changed email settings", str(b.get("host", ""))),
        "admin_email_test": ("admin", "Sent test email", ""),
    }
    return m.get(ep)


@app.after_request
def signed_in_hint(resp):
    """A cookie with no secret in it, readable on nexspark.in, so the landing page can send signed-in people to the app."""
    host = request.host.split(":")[0]
    if not host.endswith("nexspark.in"):
        return resp
    signed = bool(getattr(g, "user", None)) or (request.endpoint in ("login", "invite_accept", "reset_submit") and resp.status_code == 200 and session.get("uid"))
    if request.endpoint == "logout" or ("user" in g.__dict__ and not g.user):
        resp.delete_cookie("ns_in", domain="nexspark.in")
    elif signed and not request.cookies.get("ns_in"):
        resp.set_cookie("ns_in", "1", max_age=14 * 86400, domain="nexspark.in", secure=True, samesite="Lax")
    return resp


@app.after_request
def log_activity(resp):
    try:
        if request.endpoint == "login" and request.method == "POST":
            email = ((request.get_json(silent=True) or {}).get("email") or "").strip().lower()
            if resp.status_code == 200:
                accounts.log_event(session.get("uid"), email, "account", "Logged in", "", _ip())
            elif resp.status_code in (401, 429):
                accounts.log_event(None, email, "security", "Failed login" if resp.status_code == 401 else "Login blocked (too many attempts)", "", _ip())
            return resp
        if resp.status_code >= 400 and request.endpoint != "admin_delete":
            return resp
        d = _describe()
        if d:
            uid = session.get("uid") or (getattr(g, "user", None) and g.user["id"])
            u = getattr(g, "user", None) or (accounts.get_user(uid) if uid else None)
            if request.endpoint == "logout":
                u = getattr(g, "user", None)
            ok = resp.status_code < 400 and (resp.get_json(silent=True) or {}).get("ok", True) is not False
            kind, action, detail = d
            if not ok:
                action += " (failed)"
            accounts.log_event(u and u["id"], u and u["email"], kind, action, detail, _ip())
    except Exception:
        pass  # logging must never break the app
    return resp


@app.get("/api/admin/activity")
def admin_activity():
    admin_only()
    a = request.args
    return jsonify(items=accounts.list_activity(a.get("user", type=int), a.get("kind") or None,
                                                a.get("before", type=int), a.get("limit", 100, type=int)),
                   users=[{"id": u["id"], "name": u["name"], "email": u["email"]} for u in accounts.list_users()])


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/login")
def login_page():
    uid = session.get("uid")  # already signed in on this browser: go straight to the app
    if uid and accounts.get_user(uid) and session.get("pv", 0) == accounts.pw_ver(uid):
        return redirect("/")
    return send_from_directory("static", "login.html")


@app.post("/api/login")
def login():
    ip, now = request.remote_addr or "?", time.time()
    FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < 900]
    if len(FAILS[ip]) >= 10:
        return jsonify(ok=False, msg="Too many attempts. Try again in 15 minutes."), 429
    b = request.json or {}
    u = accounts.authenticate(b.get("email"), b.get("password"))
    if not u:
        FAILS[ip].append(now)
        return jsonify(ok=False, msg="Wrong email or password"), 401
    session.clear()
    session.permanent = True
    session["uid"] = u["id"]
    session["pv"] = accounts.pw_ver(session["uid"])
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/invite/<tok>")
def invite_page(tok):
    return send_from_directory("static", "invite.html")


@app.get("/api/invite/<tok>")
def invite_info(tok):
    inv = accounts.check_invite(tok)
    return jsonify(ok=bool(inv), email=inv and inv["email"])


TERMS_VERSION = "2026-12-15"  # date of the Terms and Privacy Policy people agree to


@app.get("/privacy")
def privacy_page():
    return send_from_directory("static", "privacy.html")


@app.get("/terms")
def terms_page():
    return send_from_directory("static", "terms.html")


@app.post("/api/invite/accept")
def invite_accept():
    b = request.json or {}
    if not b.get("agree"):
        return jsonify(ok=False, msg="Please agree to the Terms of Service and Privacy Policy."), 400
    try:
        uid = accounts.accept_invite(b.get("token", ""), b.get("email", ""), b.get("name", ""), b.get("password", ""))
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    accounts.record_terms(uid, TERMS_VERSION)
    session.clear()
    session.permanent = True
    session["uid"] = uid
    session["pv"] = accounts.pw_ver(session["uid"])
    return jsonify(ok=True)


RESETS = {}  # ip or email -> recent reset request times


@app.post("/api/forgot")
def forgot():
    email = ((request.json or {}).get("email") or "").strip().lower()
    ip, now = request.remote_addr or "?", time.time()
    done = jsonify(ok=True, msg="If that email has an account, we've sent a reset link. It expires in 1 hour.")
    for k, cap in ((ip, 10), (email, 3)):
        RESETS[k] = [t for t in RESETS.get(k, []) if now - t < 3600]
        if len(RESETS[k]) >= cap:
            return done  # same answer, so the response never reveals whether an account exists
    if "@" not in email:
        return jsonify(ok=False, msg="Enter a valid email"), 400
    RESETS[ip].append(now); RESETS[email].append(now)
    base, ip_s = (os.environ.get("PUBLIC_URL") or request.host_url).rstrip("/"), _ip()
    # everything after this point runs in the background, so a real account and an unknown email
    # get the same answer in the same time
    threading.Thread(target=_send_reset, args=(email, base, ip_s), daemon=True).start()
    return done


def _send_reset(email, base, ip):
    try:
        r = accounts.create_reset(email)
        if not r or not mailer.configured():
            return
        tok, u = r
        try:
            mailer.send_reset(u["email"], u["name"] or "there", base + "/reset/" + tok, accounts.RESET_MINUTES)
            accounts.log_event(u["id"], u["email"], "security", "Requested password reset", "", ip)
        except Exception as e:
            app.logger.warning("reset email failed: %s", e)
            accounts.log_event(u["id"], u["email"], "security", "Password reset email failed", str(e)[:200], ip)
    except Exception as e:
        app.logger.warning("reset failed: %s", e)


REQUESTS = {}  # ip -> recent access request times


@app.get("/contact")
def contact_page():
    return send_from_directory("static", "request.html")


@app.post("/api/request-access")
def request_access():
    j = request.form
    if j.get("website"):  # hidden field only bots fill in
        return jsonify(ok=True)
    first, last = (j.get("first") or "").strip()[:60], (j.get("last") or "").strip()[:60]
    name, email = f"{first} {last}".strip(), (j.get("email") or "").strip().lower()[:200]
    link, reason = (j.get("link") or "").strip()[:300], (j.get("reason") or "").strip()[:2000]
    if not first or not last:
        return jsonify(ok=False, msg="Enter your first and last name"), 400
    f = request.files.get("resume")
    if not f or not f.filename:
        return jsonify(ok=False, msg="Upload your resume first"), 400
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    data = f.read(5 * 1024 * 1024 + 1)
    if ext not in ("pdf", "doc", "docx") or not data or len(data) > 5 * 1024 * 1024 or \
       not data.startswith({"pdf": b"%PDF", "docx": b"PK", "doc": b"\xd0\xcf\x11\xe0"}[ext]):
        return jsonify(ok=False, msg="Upload a PDF or Word resume under 5 MB"), 400
    if not name or "@" not in email or "." not in email.split("@")[-1]:
        return jsonify(ok=False, msg="Enter your name and a valid email"), 400
    if len(reason) < 20:
        return jsonify(ok=False, msg="Tell us a little more about your job search (a sentence or two)"), 400
    ip, now = request.remote_addr or "?", time.time()
    REQUESTS[ip] = [t for t in REQUESTS.get(ip, []) if now - t < 3600]
    if len(REQUESTS[ip]) >= 5:
        return jsonify(ok=False, msg="Too many requests. Try again in an hour."), 429
    REQUESTS[ip].append(now)
    folder = accounts.DATA / "access_requests"
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")[:40] or "resume"
    path = folder / f"{int(now)}_{secrets.token_hex(4)}_{safe}_Resume.{ext}"
    path.write_bytes(data)
    accounts.add_access_request(name, email, link, reason, _ip(), path.name)
    threading.Thread(target=_notify_request, args=(name, email, link, reason, path), daemon=True).start()
    return jsonify(ok=True)


def _notify_request(name, email, link, reason, path):
    try:
        if not mailer.configured():
            return
        to = mailer.get_settings().get("sender") or ",".join(accounts.admin_emails())
        if to:
            mailer.send_access_request(to, name, email, link, reason, path)
    except Exception as e:
        app.logger.warning("access request email failed: %s", e)


@app.get("/api/admin/requests")
def admin_requests():
    admin_only()
    return jsonify(accounts.list_access_requests())


@app.get("/reset/<tok>")
def reset_page(tok):
    return send_from_directory("static", "reset.html")


@app.get("/api/reset/<tok>")
def reset_info(tok):
    r = accounts.check_reset(tok)
    return jsonify(ok=bool(r), email=r and r["email"])


@app.post("/api/reset")
def reset_submit():
    b = request.json or {}
    try:
        uid = accounts.reset_password(b.get("token", ""), b.get("password", ""))
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    u = accounts.get_user(uid)
    accounts.log_event(uid, u and u["email"], "security", "Reset password", "", _ip())
    session.clear()
    session.permanent = True
    session["uid"] = uid
    session["pv"] = accounts.pw_ver(uid)
    return jsonify(ok=True)


@app.get("/api/me")
def me():
    sp, ai, ap = accounts.sponsor_of(g.user)
    d = udb()
    done = d.execute("select v from settings where k='onboarded'").fetchone()
    if not done:  # accounts that were set up before the guided setup existed skip it
        master = read_json(H() / "master_resume.json", {})
        if master.get("experience") and apify_settings(d).get("searchQueries"):
            d.execute("insert or replace into settings values('onboarded','1')"); d.commit(); done = True
    return jsonify(id=g.user["id"], email=g.user["email"], name=g.user["name"], is_admin=bool(g.user["is_admin"]),
                   onboarded=bool(done), avatar=int(_avatar(g.user["id"]).stat().st_mtime) if _avatar(g.user["id"]).exists() else 0, shared_by=sp["name"] if sp else None, shared_ai=ai, shared_apify=ap)


@app.get("/api/account")
def account_get():
    a = accounts.account_info(g.user["id"]) or {}
    sp, ai, ap = accounts.sponsor_of(g.user)
    return jsonify(email=a.get("email"), name=a.get("name"), is_admin=bool(a.get("is_admin")),
                   created=a.get("created"), last_login=a.get("last_login"),
                   shared_by=sp["name"] if sp else None, shared_ai=ai, shared_apify=ap)


@app.post("/api/account")
def account_save():
    try:
        accounts.set_name(g.user["id"], (request.json or {}).get("name"))
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    return jsonify(ok=True)


def _avatar(uid):
    return accounts.DATA / "avatars" / f"{int(uid)}.jpg"


@app.get("/api/avatar/<int:uid>")
def avatar_get(uid):
    if uid != g.user["id"] and not g.user["is_admin"]:
        abort(404)
    p = _avatar(uid)
    if not p.exists():
        abort(404)
    r = send_file(p, mimetype="image/jpeg", max_age=0)
    r.headers["Cache-Control"] = "private, no-cache"
    return r


@app.post("/api/account/avatar")
def avatar_save():
    f = request.files.get("photo")
    data = f.read(600 * 1024 + 1) if f else b""
    if not data or len(data) > 600 * 1024 or not data.startswith(b"\xff\xd8"):
        return jsonify(ok=False, msg="Choose a JPG, PNG or WebP image"), 400
    p = _avatar(g.user["id"]); p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(data)
    return jsonify(ok=True, v=int(p.stat().st_mtime))


@app.post("/api/account/avatar/remove")
def avatar_remove():
    _avatar(g.user["id"]).unlink(missing_ok=True)
    return jsonify(ok=True)


@app.post("/api/account/password")
def account_password():
    b = request.json or {}
    try:
        accounts.change_password(g.user["id"], b.get("current"), b.get("new"))
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    session["pv"] = accounts.pw_ver(g.user["id"])  # keep this device signed in; others are signed out
    return jsonify(ok=True, msg="Password changed. Other devices have been signed out.")


@app.post("/api/account/delete")
def account_delete():
    uid = g.user["id"]
    if not accounts.check_own_password(uid, (request.json or {}).get("password")):
        return jsonify(ok=False, msg="That password is wrong"), 400
    _avatar(uid).unlink(missing_ok=True)
    if accounts.is_last_admin(uid):
        return jsonify(ok=False, msg="You're the only admin. Make someone else an admin first."), 400
    stop_user_run(uid)
    accounts.delete_user(uid)
    session.clear()
    return jsonify(ok=True)


@app.post("/api/onboarded")
def onboarded():
    d = udb()
    d.execute("insert or replace into settings values('onboarded',?)", ("1" if (request.json or {}).get("done", True) else "",))
    if not (request.json or {}).get("done", True):
        d.execute("delete from settings where k='onboarded'")
    d.commit()
    return jsonify(ok=True)


# ---------------- admin ----------------
@app.get("/api/admin/users")
def admin_users():
    admin_only()
    return jsonify(users=accounts.list_users(), invites=[
        {**i, "link": (os.environ.get("PUBLIC_URL") or request.host_url).rstrip("/") + "/invite/" + i["token"]} for i in accounts.list_invites()])


@app.post("/api/admin/invite")
def admin_invite():
    admin_only()
    b = request.json or {}
    email = (b.get("email") or "").strip()
    if email and "@" not in email:
        return jsonify(ok=False, msg="That email doesn't look right"), 400
    share_ai, share_apify = bool(b.get("share_ai")), bool(b.get("share_apify"))
    tok = accounts.create_invite(email, bool(b.get("admin")), g.user["id"], share_ai=share_ai, share_apify=share_apify)
    link = (os.environ.get("PUBLIC_URL") or request.host_url).rstrip("/") + "/invite/" + tok
    if not email or b.get("link_only"):  # a link anyone can use once; the admin sends it themselves
        return jsonify(ok=True, sent=False, link=link, link_only=True, msg="Invite link created. It works once and expires in 7 days.")
    if not mailer.configured():
        return jsonify(ok=True, sent=False, link=link, msg="Email isn't set up on this server yet, so send this link yourself.")
    try:
        mailer.send_invite(email, link, g.user["name"] or g.user["email"], shared=share_ai and share_apify)
        return jsonify(ok=True, sent=True, link=link, msg=f"Invite emailed to {email}.")
    except Exception as e:
        return jsonify(ok=True, sent=False, link=link, msg=f"The invite was created but the email failed ({str(e)[:120]}). Send this link yourself.")


@app.route("/api/admin/email", methods=["GET", "POST"])
def admin_email():
    admin_only()
    if request.method == "POST":
        b = request.json or {}
        if not (b.get("host") or "").strip():
            return jsonify(ok=False, msg="Enter the SMTP server"), 400
        pw = (b.get("password") or "").replace(" ", "")
        if "gmail.com" in b["host"] and pw and not (len(pw) == 16 and pw.isalpha()):
            return jsonify(ok=False, msg="That isn't a Gmail app password. Gmail needs a 16-letter app password "
                           "(Google Account → Security → App passwords), not your normal password."), 400
        b["password"] = pw if "gmail.com" in b["host"] else b.get("password")
        snd = (b.get("sender") or "").strip()
        if snd and "@" not in snd:  # "nexSpark" alone isn't a valid From; add the account address
            b["sender"] = f"{snd} <{(b.get('user') or '').strip()}>"
        mailer.save_settings({k: (str(b.get(k) or "").strip()) for k in mailer.FIELDS})
        return jsonify(ok=True, msg="Saved", **mailer.public_settings())
    return jsonify(mailer.public_settings())


@app.post("/api/admin/email/test")
def admin_email_test():
    admin_only()
    if not mailer.configured():
        return jsonify(ok=False, msg="Save the email settings first")
    try:
        mailer.send_test(g.user["email"])
        return jsonify(ok=True, msg=f"Test email sent to {g.user['email']}. Check your inbox (and spam).")
    except Exception as e:
        return jsonify(ok=False, msg="Could not send: " + str(e)[:200])


@app.get("/api/admin/usage")
def admin_usage():
    """Per-user activity for admins: searches, jobs fetched and AI calls, split into own vs shared keys."""
    admin_only()
    from datetime import date, timedelta
    today, since = date.today().isoformat(), (date.today() - timedelta(days=29)).isoformat()
    t0, t30 = time.mktime(date.today().timetuple()), time.mktime((date.today() - timedelta(days=29)).timetuple())
    out = []
    for u in accounts.list_users():
        h = accounts.user_home(u["id"])
        row = {"id": u["id"], "name": u["name"], "email": u["email"], "active": u["active"], "last_login": u.get("last_login"),
               "shares": bool(u.get("sponsor_id") == g.user["id"] and (u.get("share_ai") or u.get("share_apify"))),
               "today": {}, "month": {}, "providers": {}, "last_search": None, "keys_own": 0, "apify_own": False}
        if (h / "state.db").exists():
            d = connect(h / "state.db")
            for key, day0, ts0 in (("today", today, t0), ("month", since, t30)):
                ai = dict(d.execute("select shared, sum(calls) from usage_log where day>=? group by shared", (day0,)).fetchall())
                runs = d.execute("select count(*), coalesce(sum(dry),0), coalesce(sum(case when shared_apify=0 then apify_jobs end),0), "
                                 "coalesce(sum(case when shared_apify=1 then apify_jobs end),0) from run_log where started>=?", (ts0,)).fetchone()
                row[key] = {"ai_own": ai.get(0, 0), "ai_shared": ai.get(1, 0), "searches": runs[0] - runs[1],
                            "previews": runs[1], "jobs_own": runs[2], "jobs_shared": runs[3]}
            for p, sh, c in d.execute("select provider, shared, sum(calls) from usage_log where day>=? group by provider, shared", (since,)):
                row["providers"].setdefault(p, [0, 0])[sh] += c
            row["last_search"] = d.execute("select max(started) from run_log").fetchone()[0]
            row["keys_own"] = d.execute("select count(*) from keys where provider!='apify'").fetchone()[0]
            row["apify_own"] = bool(load_apify(d).get("token"))
        out.append(row)
    return jsonify(users=out)


@app.post("/api/admin/invite/revoke")
def admin_revoke():
    admin_only()
    accounts.revoke_invite((request.json or {}).get("token", ""))
    return jsonify(ok=True)


@app.post("/api/admin/users/<int:uid>/sharing")
def admin_sharing(uid):
    """Turn sharing of this admin's AI keys / Apify token with a user on or off."""
    admin_only()
    if uid == g.user["id"]:
        return jsonify(ok=False, msg="You already use your own keys"), 400
    b = request.json or {}
    accounts.set_sharing(uid, g.user["id"], bool(b.get("share_ai")), bool(b.get("share_apify")))
    return jsonify(ok=True)


def stop_user_run(uid):
    p = PROCS.pop(uid, None)
    if p and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


@app.post("/api/admin/users/<int:uid>/active")
def admin_active(uid):
    admin_only()
    if uid == g.user["id"]:
        return jsonify(ok=False, msg="You can't disable your own account"), 400
    active = bool((request.json or {}).get("active"))
    accounts.set_active(uid, active)
    if not active:
        stop_user_run(uid)  # disabling also stops any search they have running
    return jsonify(ok=True)


@app.post("/api/admin/users/<int:uid>/role")
def admin_role(uid):
    admin_only()
    if uid == g.user["id"]:
        return jsonify(ok=False, msg="You can't change your own role"), 400
    try:
        accounts.set_admin(uid, bool((request.json or {}).get("admin")))
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    return jsonify(ok=True)


@app.post("/api/admin/users/<int:uid>/delete")
def admin_delete(uid):
    admin_only()
    if uid == g.user["id"]:
        return jsonify(ok=False, msg="You can't delete your own account"), 400
    u = next((x for x in accounts.list_users() if x["id"] == uid), None)
    if not u:
        return jsonify(ok=False, msg="Account not found"), 404
    if ((request.json or {}).get("confirm_email") or "").strip().lower() != u["email"]:
        return jsonify(ok=False, msg="The email you typed doesn't match"), 400
    stop_user_run(uid)
    accounts.delete_user(uid)
    return jsonify(ok=True, msg=f"Deleted {u['email']} and all their data")


# ---------------- per-user helpers ----------------
def H():
    return accounts.user_home(g.user["id"])


def udb():
    return connect(H() / "state.db")


def ucfg():
    return yaml.safe_load((H() / "config.yaml").read_text()) or {}


def sharing(user=None):
    """(sponsor's state.db path or None, Apify token shared with this user or '', sponsor name)"""
    sp, ai, ap = accounts.sponsor_of(user or g.user)
    if not sp:
        return None, "", None
    sp_home = accounts.user_home(sp["id"])
    tok = ""
    if ap and (sp_home / "state.db").exists():
        tok = load_apify(connect(sp_home / "state.db")).get("token", "")
    return (sp_home / "state.db") if ai and (sp_home / "state.db").exists() else None, tok, sp["name"]


def urouter(d=None, cfg=None):
    """Only this user's saved keys plus keys an admin shared with them; never the server's own keys."""
    shared_path = sharing()[0]
    return Router(cfg or ucfg(), d or udb(), env={}, shared_db=connect(shared_path) if shared_path else None)


def apify_settings(d, cfg=None):
    cfg = cfg or ucfg()
    base = ((cfg.get("sources") or {}).get("apify") or [{"actor_id": "cheap_scraper/linkedin-job-scraper", "input": {}}])[0]
    return load_apify(d, {"actor_id": base["actor_id"], **base.get("input", {}), "token": ""})


save_apify = store_save_apify


def read_json(p, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def _alive(pid):
    """Is a search process with this id still running (one this server didn't start, e.g. after a restart)?"""
    try:
        return bool(pid) and b"pipeline.py" in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False


def run_state(uid, home):
    st = read_json(home / "run.json", {"running": False})
    if not st.get("running") and st.get("finished") and not st.get("logged") and not st.get("cancelled"):
        p = read_json(home / "progress.json", {})
        detail = st.get("error") or (f"{p.get('found', 0)} found, {p.get('passed', 0)} after filters, {p.get('ready', 0)} ready"
                                     if p.get("found") is not None else "")
        u = accounts.get_user(uid)
        accounts.log_event(uid, u and u["email"], "search", "Search failed" if st.get("error") else "Search finished", detail)
        st["logged"] = True
        (home / "run.json").write_text(json.dumps(st))
    proc = PROCS.get(uid)
    if proc is not None and proc.poll() is not None:  # finished: reap it
        PROCS.pop(uid, None)
        if st.get("running"):
            tail = (home / "run.log").read_text(errors="replace").strip().splitlines()[-1:] if (home / "run.log").exists() else []
            st = {"running": False, "error": "The search stopped unexpectedly. " + (tail[0][:200] if tail else "")}
            (home / "run.json").write_text(json.dumps(st))
    elif st.get("running") and proc is None and not _alive(st.get("pid")):
        st = {"running": False, "error": "The search was interrupted (server restarted). Run it again to continue."}
        (home / "run.json").write_text(json.dumps(st))
    return st


# ---------------- pages ----------------
@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/api/state")
def state():
    d, cfg = udb(), ucfg()
    r = urouter(d, cfg)
    ids = {(p, k): i for i, p, k in get_keys(d)}
    names = dict(d.execute("select id, label from keys").fetchall())
    keys = []
    for k in r.status():
        k["id"] = None if k.get("shared") else ids.get((k["provider"], k["key"]))
        k["label"] = _key_name(names.get(k["id"]))
        if k.get("shared"):
            k["masked"] = "shared by " + (sharing()[2] or "admin")
        k.pop("key")  # never send a full key back to the browser
        keys.append(k)
    jobs = []
    master = read_json(H() / "master_resume.json", {})
    answered = facts_mod.answered(H())
    for x in d.execute("select id,title,company,location,source,score,tier,track,status,url,posted,parsed,applied_on,"
                       "substr(description,1,1800),logo,coalesce(archived,0),links from jobs where score is not null order by "
                       "(status='ready') desc, score desc limit 300"):
        meta = json.loads(x[11]) if x[11] else {}
        jobs.append({"id": x[0], "title": x[1], "company": x[2], "location": x[3], "source": x[4], "score": x[5],
                     "tier": x[6], "track": x[7], "status": x[8], "url": x[9], "posted": x[10], "applied_on": x[12],
                     "verdict": meta.get("verdict"), "gaps": meta.get("gaps", []), "red_flags": meta.get("red_flags", []),
                     "warnings": meta.get("warnings", []), "cover_note": meta.get("cover_note"),
                     "inferred": meta.get("inferred", []), "key_skills": meta.get("key_skills", []),
                     "tailored_summary": meta.get("summary") if tailored_summary(meta) else None,
                     "outreach": meta.get("outreach"), "why_company": meta.get("why_company"), "why_fit": meta.get("why_fit"), "notes": meta.get("notes") or "", "followed_up": meta.get("followed_up"), "follow_up": meta.get("follow_up"), "prep": meta.get("prep"), "description": x[13], "logo": x[14], "archived": bool(x[15]),
                     "links": json.loads(x[16] or "{}"),
                     "diff": [{"o": b["original"], "n": b["text"]} for p in meta.get("projects", [])
                              for b in p["bullets"] if b["text"] != b["original"]],
                     **resume_layout(meta, master, x[7]),
                     "ask": _questions(meta, answered), "from_answers": meta.get("from_answers", []),
                     "tailored": tailored(meta)})
    def why(st):
        r = st.split(":", 1)[1] if ":" in st else st
        if r.startswith("below"):
            return f"Asked for less experience than your minimum ({r.replace('below ', '')})."
        if r.startswith("needs"):
            return f"Asked for more experience than your limit ({r.replace('needs ', '')})."
        return {"title": "The title didn't match the job titles you're looking for.",
                "title-excluded": "The title had a word you chose to exclude.",
                "location": "The location isn't one you allow.",
                "stale": "The posting was older than your maximum posting age.",
                "dealbreaker": "The description mentioned one of your dealbreakers."}.get(r, "Filtered out by your rules.")
    for x in d.execute("select id,title,company,location,source,status,url,posted,substr(description,1,1800),logo,"
                       "coalesce(archived,0),links from jobs "
                       "where status like 'filtered:%' order by rowid desc limit 400"):
        jobs.append({"id": x[0], "title": x[1], "company": x[2], "location": x[3], "source": x[4], "score": None,
                     "tier": None, "track": None, "status": "filtered", "reason": x[5].split(":", 1)[1], "url": x[6],
                     "posted": x[7], "applied_on": None, "verdict": why(x[5]), "gaps": [], "red_flags": [],
                     "warnings": [], "cover_note": None, "outreach": None, "description": x[8], "diff": [],
                     "logo": x[9], "archived": bool(x[10]), "links": json.loads(x[11] or "{}")})
    pri = [w.lower() for w in (cfg.get("profile") or {}).get("priority_locations") or []]
    for j in jobs:
        j["priority"] = bool(pri) and any(w in (j["location"] or "").lower() for w in pri)
    jobs.sort(key=lambda j: (j["status"] != "ready", not j["priority"], -(j["score"] or 0)))
    counts = dict(d.execute("select case when status like 'filtered%' then 'filtered' else status end,count(*) "
                            "from jobs where not coalesce(archived,0) group by 1").fetchall())
    st = run_state(g.user["id"], H())
    inbox = [x for x in mail_watch.alerts(H()) if x.get("state") == "new"]
    return jsonify(keys=keys, providers=list(cfg.get("providers") or {}), jobs=jobs, counts=counts, alerts=inbox,
                   run={"running": bool(st.get("running")), "progress": read_json(H() / "progress.json", {}),
                        "error": st.get("error"), "cancelled": bool(st.get("cancelled")),
                        "started": st.get("started"), "finished": st.get("finished")})


# ---------------- AI keys ----------------
@app.post("/api/keys")
def add_key():
    b = request.json or {}
    if b.get("provider") not in (ucfg().get("providers") or {}) or not b.get("key", "").strip():
        return jsonify(ok=False, msg="Pick a provider and paste a key"), 400
    d = udb()
    name = str(b.get("label") or "").strip()[:40]
    for k in [x.strip() for x in b["key"].replace("\n", ",").split(",") if x.strip()]:
        store_add_key(d, b["provider"], k, name)
    d.commit()
    return jsonify(ok=True)


@app.post("/api/keys/rename")
def rename_key():
    """A name for a saved key (AI or Apify), so several keys are easy to tell apart."""
    b = request.json or {}
    d = udb()
    d.execute("update keys set label=? where id=?", (str(b.get("label") or "").strip()[:40], int(b.get("id") or 0)))
    d.commit()
    return jsonify(ok=True)


@app.post("/api/keys/delete")
def del_key():
    d = udb()
    d.execute("delete from keys where id=?", ((request.json or {}).get("id"),))
    d.commit()
    return jsonify(ok=True)


@app.post("/api/keys/test")
def test_key():
    b = request.json or {}
    d = udb()
    r = urouter(d)
    row = next(((p, k) for i, p, k in get_keys(d) if i == b.get("id")), None)
    name, key = row if row else (b.get("provider"), "none")
    p = r.providers.get(name)
    if not p or (key == "none" and not p.get("no_key")):
        return jsonify(ok=False, msg="Key not found")
    try:
        model = p["models"]["default"]
        r._client(name, p, key).chat.completions.create(
            model=model, max_tokens=5, timeout=30, messages=[{"role": "user", "content": "say ok"}])
        return jsonify(ok=True, msg=f"works with model {model}")
    except Exception as e:
        return jsonify(ok=False, msg=str(e)[:200])


# ---------------- search settings (Apify) ----------------
@app.route("/api/settings", methods=["GET", "POST"])
def settings():
    d = udb()
    if request.method == "POST":
        new = {k: v for k, v in (request.json or {}).items() if k not in ("token", "tokens", "token_set")}
        save_apify(d, new)
    s = apify_settings(d)
    s.pop("tokens", None)  # keys never go to the browser
    return jsonify({**s, "token": ("…" + s["token"][-4:]) if s.get("token") else "", "token_set": bool(s.get("token"))})


APIFY_CHECK = {}


def apify_token_status(tok):
    """Verify the token against Apify (cached per token)."""
    if not tok:
        return False, "not set"
    if tok not in APIFY_CHECK:
        import requests
        try:
            r = requests.get("https://api.apify.com/v2/users/me", params={"token": tok}, timeout=10)
            APIFY_CHECK[tok] = (True, "valid (user " + r.json()["data"].get("username", "?") + ")") if r.ok \
                else (False, "rejected by Apify — check the token")
        except Exception as e:
            return False, "could not reach Apify: " + str(e)[:80]
    return APIFY_CHECK[tok]


@app.post("/api/settings/token")
def set_token():
    """Adds an Apify key (checked with Apify first). Several keys can be saved; searches use all of them."""
    d = udb()
    tok = (request.json or {}).get("token", "").strip()
    if not tok:
        return jsonify(ok=False, msg="Token is empty")
    ok, msg = apify_token_status(tok)
    if not ok:
        return jsonify(ok=False, msg="Not saved. Token " + msg)
    if not store_add_key(d, "apify", tok, str((request.json or {}).get("label") or "").strip()[:40]):
        return jsonify(ok=False, msg="This key is already saved.")
    d.commit()
    return jsonify(ok=True, msg="Saved. Token " + msg)


APIFY_USAGE = {}


def apify_usage(tok):
    """(used, limit) in USD this month, from Apify; cached 5 minutes."""
    u = APIFY_USAGE.get(tok)
    if not u or time.time() - u[0] > 300:
        import requests
        try:
            dd = requests.get("https://api.apify.com/v2/users/me/limits", params={"token": tok}, timeout=10).json().get("data") or {}
            u = (time.time(), round(float((dd.get("current") or {}).get("monthlyUsageUsd") or 0), 2),
                 round(float((dd.get("limits") or {}).get("maxMonthlyUsageUsd") or 0), 2))
            APIFY_USAGE[tok] = u
        except Exception:
            return None, None
    return u[1], u[2]


@app.get("/api/apify/status")
def apify_status():
    """Saved Apify keys as rows like the AI keys: masked key, state, and this month's credit use."""
    d = udb()
    apify_settings(d)  # moves a key saved the old way into the key list
    _, shared_tok, sp_name = sharing()
    rows = []
    names = dict(d.execute("select id, label from keys where provider='apify'").fetchall())
    for i, _, tok in get_keys(d, "apify"):
        ok, msg = apify_token_status(tok)
        used, limit = apify_usage(tok) if ok else (None, None)
        state = "invalid" if not ok else "exhausted" if limit and used is not None and used >= limit else "ok"
        rows.append({"id": i, "masked": "…" + tok[-4:], "state": state, "note": msg, "used": used, "limit": limit,
                     "label": _key_name(names.get(i))})
    return jsonify(keys=rows, shared=bool(shared_tok), shared_by=sp_name if shared_tok else None)


@app.post("/api/apify/test")
def apify_test():
    """Check one Apify key (id) or all of them, asking Apify fresh (no saved answer)."""
    want = (request.json or {}).get("id")
    out = []
    for i, _, tok in get_keys(udb(), "apify"):
        if want and int(want) != i:
            continue
        APIFY_CHECK.pop(tok, None); APIFY_USAGE.pop(tok, None)
        ok, msg = apify_token_status(tok)
        used, limit = apify_usage(tok) if ok else (None, None)
        if ok and limit and used is not None and used >= limit:
            ok, msg = False, "this month's credit is used up"
        out.append({"id": i, "masked": "…" + tok[-4:], "ok": ok, "msg": msg})
    return jsonify(ok=all(x["ok"] for x in out), keys=out)


@app.post("/api/apify/remove")
def apify_remove():
    d = udb()
    d.execute("delete from keys where id=? and provider='apify'", (int((request.json or {}).get("id") or 0),))
    d.commit()
    return jsonify(ok=True)


@app.get("/api/setup")
def setup():
    d, cfg = udb(), ucfg()
    s = apify_settings(d, cfg)
    tok = s.get("token", "")
    _, shared_tok, sp_name = sharing()
    if not tok and shared_tok:
        ok, msg = apify_token_status(shared_tok)
        msg = f"shared by {sp_name}" if ok else f"shared by {sp_name}, but it isn't working"
    else:
        ok, msg = apify_token_status(tok)
        msg = (f"…{tok[-4:]} — " if tok else "") + msg
    items = [{"name": "Apify token", "ok": ok, "msg": msg, "tab": "cfg"}]
    keys = [k for k in urouter(d, cfg).status() if k.get("key") != "none"]
    good = [k for k in keys if k.get("state") != "invalid"]
    nshared = sum(1 for k in keys if k.get("shared"))
    items.append({"name": "AI key", "ok": bool(good), "tab": "cfg",
                  "msg": (f"shared by {sp_name}" if nshared == len(keys) else f"{len(good)} usable of {len(keys)}")
                  if keys else "none saved — add at least one"})
    master = read_json(H() / "master_resume.json", {})
    items.append({"name": "Resume", "ok": bool(master.get("experience")), "tab": "res",
                  "msg": "uploaded" if master.get("experience") else "upload your resume"})
    items.append({"name": "Job titles", "ok": bool(s.get("searchQueries")), "tab": "cfg",
                  "msg": f"{len(s.get('searchQueries') or [])} to search" if s.get("searchQueries") else "add what to search for"})
    todo = (H() / "answers.yaml").read_text().count("TODO") if (H() / "answers.yaml").exists() else 0
    items.append({"name": "Screening answers", "ok": todo == 0, "tab": "ans",
                  "msg": "complete" if todo == 0 else f"{todo} left to fill in"})
    return jsonify(items=items, ready=all(i["ok"] for i in items[:4]))


# ---------------- runs ----------------
@app.post("/api/run")
def run():
    b = request.json or {}
    ok, msg, code = _launch(g.user, H(), bool(b.get("dry")), int(b.get("max_jobs") or 0))
    return (jsonify(ok=True), 200) if ok else (jsonify(ok=False, msg=msg), code)


def _launch(user, home, dry=False, n=0):
    uid = user["id"]
    if run_state(uid, home).get("running"):
        return False, "A search is already running", 409
    if sum(1 for p in PROCS.values() if p.poll() is None) >= MAX_RUNS:
        return False, "The server is busy with other searches. Try again in a few minutes.", 429
    n = max(0, min(1000, n))
    env = {k: v for k, v in os.environ.items() if not (k.endswith("_KEYS") or k in ("APIFY_TOKEN", "SECRET_KEY"))}
    env.update(JOBAGENT_HOME=str(home), PYTHONUNBUFFERED="1")
    shared_path, shared_tok, _ = sharing(user)
    if shared_path:
        env["JOBAGENT_SHARED_DB"] = str(shared_path)
    cfg = yaml.safe_load((home / "config.yaml").read_text()) or {}
    if shared_tok and not apify_settings(connect(home / "state.db"), cfg).get("token"):
        env["APIFY_TOKEN"] = shared_tok  # the user's own token, if saved, still takes priority
    args = [sys.executable, str(CODE / "pipeline.py"), "run"] + (["--dry"] if dry else []) + (["--max", str(n)] if n else [])
    (home / "progress.json").write_text("{}")
    (home / "run.json").write_text(json.dumps({"running": True, "started": time.time()}))
    with open(home / "run.log", "w") as log:
        PROCS[uid] = subprocess.Popen(args, env=env, cwd=str(CODE), stdout=log, stderr=subprocess.STDOUT,
                                      start_new_session=True)
    return True, "", 200


# ---------------- scheduled search ----------------
FILTERS = ("postedWithin", "workType", "maxJobs")


MAX_SCHEDULES = 10


def _schedules(home):
    p = home / "schedules.json"
    items = read_json(p, []) if p.exists() else []
    old = home / "schedule.json"  # the single schedule saved before several were allowed
    if old.exists():
        o = read_json(old, None)
        if o and o.get("at"):
            items.append({"id": secrets.token_hex(4), **o})
        p.write_text(json.dumps(items))
        old.unlink(missing_ok=True)
    return sorted(items, key=lambda x: x.get("at", 0))


REPEATS = ("once", "daily", "weekdays", "weekly")


def _next_at(x):
    """Next run time of a repeating schedule after now; the user's timezone decides which days are weekdays."""
    at, step = x["at"], 7 * 86400 if x.get("repeat") == "weekly" else 86400
    while True:
        at += step
        local = time.gmtime(at - x.get("tz", 0) * 60)  # tz is the browser's getTimezoneOffset, in minutes
        if at > time.time() and not (x.get("repeat") == "weekdays" and local.tm_wday >= 5):
            return at


@app.route("/api/schedule", methods=["GET", "POST"])
def schedule():
    home = H()
    items = _schedules(home)
    if request.method == "POST":
        b = request.json or {}
        if b.get("remove"):
            items = [x for x in items if x["id"] != b["remove"]]
        else:
            at = float(b.get("at") or 0)
            if at < time.time() + 30:
                return jsonify(ok=False, msg="Pick a time in the future."), 400
            f = {k: b[k] for k in FILTERS if k in b}
            f["maxJobs"] = max(1, min(1000, int(f.get("maxJobs") or 200)))
            rep = b.get("repeat") if b.get("repeat") in REPEATS else "once"
            tz = max(-900, min(900, int(b.get("tz") or 0)))
            if b.get("id"):
                items = [{**x, "at": at, "filters": f, "repeat": rep, "tz": tz} if x["id"] == b["id"] else x for x in items]
            elif len(items) >= MAX_SCHEDULES:
                return jsonify(ok=False, msg=f"You can have up to {MAX_SCHEDULES} scheduled searches."), 400
            else:
                items.append({"id": secrets.token_hex(4), "at": at, "filters": f, "repeat": rep, "tz": tz})
        items.sort(key=lambda x: x["at"])
        (home / "schedules.json").write_text(json.dumps(items))
    return jsonify(ok=True, items=items)


NOTIFY_DEFAULT = {"digest": False, "hour": 9, "tz": 0, "follow_days": 7, "last": "", "since": "", "sent": []}


def _notify(home):
    return {**NOTIFY_DEFAULT, **read_json(home / "notify.json", {})}


@app.route("/api/notify", methods=["GET", "POST"])
def notify_settings():
    home = H()
    n = _notify(home)
    if request.method == "POST":
        b = request.json or {}
        if "digest" in b:
            n["digest"] = bool(b["digest"])
        if "hour" in b:
            n["hour"] = max(0, min(23, int(b["hour"])))
        if "tz" in b:
            n["tz"] = max(-900, min(900, int(b["tz"])))
        if "follow_days" in b:
            n["follow_days"] = max(1, min(60, int(b["follow_days"])))
        if n["digest"] and not n.get("since"):
            n["since"] = time.strftime("%Y-%m-%d", time.gmtime(time.time() - n["tz"] * 60))  # start from today, not the whole backlog
        (home / "notify.json").write_text(json.dumps(n))
    return jsonify(ok=True, **{k: n[k] for k in ("digest", "hour", "tz", "follow_days")})


def _digest(uid, home):
    n = _notify(home)
    if not n["digest"]:
        return
    local = time.gmtime(time.time() - n["tz"] * 60)
    today = time.strftime("%Y-%m-%d", local)
    if local.tm_hour < n["hour"] or n["last"] >= today:
        return
    sent = set(n["sent"])
    d = connect(home / "state.db")
    rows = [r for r in d.execute("select id,title,company,score,location from jobs where status='ready' and tier in ('A','B') "
                                 "and coalesce(archived,0)=0 and created>=? order by score desc", (n.get("since") or n["last"],)) if r[0] not in sent]
    n["last"] = n["since"] = today
    n["sent"] = (n["sent"] + [r[0] for r in rows])[-3000:]
    (home / "notify.json").write_text(json.dumps(n))
    u = accounts.get_user(uid)
    if not rows or not u or not mailer.configured():
        return
    try:
        mailer.send_digest(u["email"], u["name"] or "there", (os.environ.get("PUBLIC_URL") or "https://app.nexspark.in").rstrip("/"),
                           [{"title": r[1], "company": r[2], "score": r[3], "location": r[4]} for r in rows])
    except Exception as e:
        app.logger.warning("digest email failed: %s", e)


def _sched_done_mail(uid, home):
    f = home / "sched_mail.json"
    if not f.exists() or run_state(uid, home).get("running"):
        return
    f.unlink()
    st, p = read_json(home / "run.json", {}), read_json(home / "progress.json", {})
    if st.get("cancelled"):
        return
    u = accounts.get_user(uid)
    if not u or not mailer.configured():
        return
    try:
        top = []
        if not st.get("error") and p.get("ready"):
            d = connect(home / "state.db")
            rows = d.execute("select title,company,score,location from jobs where status='ready' and coalesce(archived,0)=0 "
                             "order by created desc, score desc limit ?", (int(p.get("ready") or 0),)).fetchall()
            top = sorted(({"title": r[0], "company": r[1], "score": r[2], "location": r[3]} for r in rows), key=lambda j: -(j["score"] or 0))
        mailer.send_schedule_done(u["email"], u["name"] or "there", (os.environ.get("PUBLIC_URL") or "https://app.nexspark.in").rstrip("/"),
                                  st.get("error"), p.get("found"), p.get("passed"), p.get("ready"), top)
    except Exception as e:
        app.logger.warning("schedule email failed: %s", e)


def _fire_schedules():
    while True:
        time.sleep(30)
        try:
            for u in accounts.list_users():
                home = accounts.user_home(u["id"])
                _sched_done_mail(u["id"], home)
                _digest(u["id"], home)
                if not ((home / "schedules.json").exists() or (home / "schedule.json").exists()):
                    continue
                items = _schedules(home)
                due = [x for x in items if x.get("at", 0) <= time.time()]
                if not due:
                    continue
                user = accounts.get_user(u["id"])
                if not user or not user.get("active", 1) or run_state(u["id"], home).get("running"):
                    continue  # retried on the next tick once the current search ends
                sc = due[0]
                d = connect(home / "state.db")
                cur = load_apify(d, {})
                cur.pop("tokens", None)
                save_apify(d, {**cur, **sc.get("filters", {}), "fetchJobDetails": True})
                ok, msg, code = _launch(user, home)
                if ok:
                    (home / "sched_mail.json").write_text(json.dumps({"at": sc["at"]}))
                if ok or code != 429:
                    items = [x if x["id"] != sc["id"] or x.get("repeat", "once") == "once" else {**x, "at": _next_at(x)}
                             for x in _schedules(home)]
                    items = [x for x in items if not (x["id"] == sc["id"] and x.get("repeat", "once") == "once")]
                    items.sort(key=lambda x: x["at"])
                    (home / "schedules.json").write_text(json.dumps(items))
                if not ok and code != 429:
                    (home / "run.json").write_text(json.dumps({"running": False, "error": "Scheduled search: " + msg}))
        except Exception as ex:
            print("schedule:", ex, flush=True)


threading.Thread(target=_fire_schedules, daemon=True).start()


# ---------- email connect ----------
MAIL_BUSY = set()


def _user_router(user, home):
    sp = sharing(user)[0]
    cfg = yaml.safe_load((home / "config.yaml").read_text()) or {}
    return Router(cfg, connect(home / "state.db"), env={}, shared_db=connect(sp) if sp else None)


def _mail_check(user):
    uid = user["id"]
    if uid in MAIL_BUSY:
        return
    MAIL_BUSY.add(uid)
    try:
        home = accounts.user_home(uid)
        mail_watch.check(home, connect(home / "state.db"), _user_router(user, home), log=lambda m: print(m, flush=True))
    except Exception as ex:
        print("mail:", ex, flush=True)
    finally:
        MAIL_BUSY.discard(uid)


def _mail_loop():
    while True:
        time.sleep(60)
        try:
            for u in accounts.list_users():
                home = accounts.user_home(u["id"])
                for a in mail_watch.due_reminders(home):
                    if a["remind"].get("email") and mailer.configured():
                        try:
                            d = connect(home / "state.db")
                            r = d.execute("select title,company from jobs where id=?", (a["jid"],)).fetchone()
                            mailer.send_reminder(u["email"], u.get("name") or "there",
                                                 (os.environ.get("PUBLIC_URL") or "https://app.nexspark.in").rstrip("/"),
                                                 r[0] if r else "", r[1] if r else "", a)
                        except Exception as ex:
                            print("reminder mail:", ex, flush=True)
                if mail_watch.due(home):
                    user = accounts.get_user(u["id"])
                    if user and user.get("active", 1):
                        t0 = time.time()
                        _mail_check(user)
                        print(f"mail check user {u['id']}: {time.time() - t0:.0f}s", flush=True)
        except Exception as ex:
            print("mail loop:", ex, flush=True)


threading.Thread(target=_mail_loop, daemon=True).start()


@app.get("/api/mail")
def mail_get():
    return jsonify(ok=True, checking=g.user["id"] in MAIL_BUSY, **mail_watch.public(H()))


@app.post("/api/mail")
def mail_connect():
    b = request.json or {}
    addr = str(b.get("email") or "").strip()
    pw = re.sub(r"\s+", "", str(b.get("password") or ""))
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr) or not pw:
        return jsonify(ok=False, msg="Enter your email address and app password.")
    host = mail_watch.host_for(addr, b.get("host"))
    if not host:
        return jsonify(ok=False, need_host=True, msg="Enter your mail server (IMAP) address.")
    err = mail_watch.test_login(addr, pw, host)
    if err:
        return jsonify(ok=False, msg=err)
    mail_watch.connect_mail(H(), addr, pw, host)
    threading.Thread(target=_mail_check, args=(dict(g.user),), daemon=True).start()
    return jsonify(ok=True, **mail_watch.public(H()))


@app.delete("/api/mail")
def mail_disconnect():
    mail_watch.disconnect(H())
    return jsonify(ok=True)


@app.post("/api/mail/check")
def mail_check_now():
    if not mail_watch.load(H()):
        abort(400)
    threading.Thread(target=_mail_check, args=(dict(g.user),), daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/alerts/<aid>")
def alert_act(aid):
    act = (request.json or {}).get("action")
    items = mail_watch.alerts(H())
    a = next((x for x in items if x["id"] == aid), None)
    if not a or act not in ("apply", "dismiss", "remind"):
        abort(404)
    if act == "remind":
        body = request.json or {}
        if not a.get("event_at"):
            return jsonify(ok=False, msg="No interview time found in this email."), 400
        email, push = bool(body.get("email")), bool(body.get("push"))
        if email or push:
            a["remind"] = {"email": email, "push": push, "sent": 0}
        else:
            a.pop("remind", None)
        mail_watch.save_alerts(H(), items)
        return jsonify(ok=True, remind=a.get("remind"))
    if act == "apply" and a.get("status"):
        d = udb()
        d.execute("update jobs set status=? where id=? and status in ('applied','interview')", (a["status"], a["jid"]))
        d.commit()
    if act == "dismiss":
        a["state"] = "dismissed"  # moving the job keeps the alert until you dismiss it
    mail_watch.save_alerts(H(), items)
    return jsonify(ok=True)


@app.post("/api/run/stop")
def stop_run():
    p = PROCS.pop(g.user["id"], None)
    if p and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
            p.wait(timeout=10)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
    elif _alive(pid := read_json(H() / "run.json", {}).get("pid")):  # a search this server didn't start
        try:
            os.kill(int(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
    # record it as stopped by the user, not as a failure
    (H() / "run.json").write_text(json.dumps({"running": False, "error": None, "cancelled": True, "finished": time.time()}))
    return jsonify(ok=True)


# ---------------- jobs ----------------
@app.post("/api/jobs/<jid>/mark")
def mark(jid):
    s = (request.json or {}).get("status")
    if s not in ("ready", "applied", "interview", "rejected", "skip"):
        abort(400)
    d = udb()
    today = time.strftime("%Y-%m-%d")
    # keep the applied date when moving on to interview; set it on applied if missing; clear it only when going back to ready or skip
    d.execute("update jobs set status=?, applied_on=case when ?='applied' then coalesce(applied_on, ?) when ? in ('ready','skip') then null else applied_on end where id=?",
              (s, s, today, s, jid))
    d.commit()
    return jsonify(ok=True)


@app.post("/api/jobs/archive")
def archive():
    """Archive (or restore) jobs: hidden from the job lists, their status and resume kept as they were."""
    b = request.json or {}
    ids = [str(x) for x in b.get("ids") or []][:500]
    if not ids:
        abort(400)
    d = udb()
    d.executemany("update jobs set archived=? where id=?", [(1 if b.get("archived", True) else 0, i) for i in ids])
    d.commit()
    return jsonify(ok=True)


def tailored_summary(meta):
    s = (meta.get("summary") or "").strip()
    master = read_json(H() / "master_resume.json", {})
    return bool(s) and s not in [v.strip() for v in (master.get("summaries") or {}).values()]


def _key_name(label):
    """The name the user gave a key; notes the app wrote itself are not names."""
    return "" if not label or label in ("moved from settings", "from .env", "audit") else label


def _questions(meta, answered):
    """Skills this job asks for that the resume doesn't show and the user hasn't answered about yet."""
    import resume_builder as rb
    out = []
    for k in meta.get("keywords_missing") or []:
        k = str(k).strip()
        if (k and len(k) <= 40 and len(k.split()) <= 4 and facts_mod.key(k) not in answered and not rb.CRED.search(k)
                and not re.search(r"\d", k) and facts_mod.key(k) not in [facts_mod.key(x) for x in out]):
            out.append(k)
    return out[:8]


def resume_layout(meta, master, track):
    """Changes besides reworded bullets: a new headline, bullets left out for this job, projects moved up."""
    if not meta.get("projects"):
        return {}
    heads = master.get("headlines") or {}
    h = (meta.get("headline") or "").strip()
    order = [p["name"] for e in master.get("experience") or [] for p in e.get("projects") or []]
    used_ids = {b["id"] for p in meta["projects"] for b in p["bullets"]}
    used = [p["name"] for p in meta["projects"]]
    return {
        "headline": {"o": heads.get(track) or next(iter(heads.values()), ""), "n": h}
        if h and h not in [v.strip() for v in heads.values()] else None,
        "left_out": [b["text"] for e in master.get("experience") or [] for p in e.get("projects") or []
                     for b in p["bullets"] if b["id"] not in used_ids],
        "moved_up": used if used != [x for x in order if x in used] else [],
    }


MSG_FIELDS = {"cover_note": "under 120 words, specific to this job, no cliches",
              "outreach": "LinkedIn message to a recruiter or hiring manager, under 300 characters",
              "why_company": "answer to 'Why do you want to work here?', first person, under 70 words, about this company and role",
              "why_fit": "answer to 'Why are you a good fit for this role?', first person, under 70 words",
              "follow_up": "short, polite follow-up message to the recruiter about an application sent a while ago with no reply yet, under 400 characters, no pressure"}
KIT_KEYS = ("cover_note", "outreach", "why_company", "why_fit")


def msg_sys(keys):
    return ("You write short application texts for ONE job candidate applying to ONE job. Use only facts from the "
            "candidate's resume and the job post: never invent employers, tools, numbers, outcomes or credentials. "
            "Reply with JSON only: " + json.dumps({k: MSG_FIELDS[k] for k in keys}))


def _job_meta(d, jid):
    r = d.execute("select parsed from jobs where id=?", (jid,)).fetchone()
    if not r:
        abort(404)
    return json.loads(r[0] or "{}")


def _save_meta(d, jid, meta):
    d.execute("update jobs set parsed=? where id=?", (json.dumps(meta), jid))
    d.commit()


@app.post("/api/jobs/<jid>/notes")
def job_notes(jid):
    d = udb()
    meta = _job_meta(d, jid)
    meta["notes"] = str((request.json or {}).get("notes") or "")[:5000]
    _save_meta(d, jid, meta)
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/followed-up")
def job_followed_up(jid):
    d = udb()
    meta = _job_meta(d, jid)
    meta["followed_up"] = time.strftime("%Y-%m-%d") if (request.json or {}).get("done", True) else None
    _save_meta(d, jid, meta)
    return jsonify(ok=True, followed_up=meta["followed_up"])


PREP_SYS = ("You help ONE candidate prepare for an interview for ONE job. Use only the candidate's resume and the job post: "
            "never invent employers, tools, numbers, outcomes or facts about the company. Reply with JSON only: "
            '{"company": "2-3 sentences on the company and team, only from the job post", '
            '"questions": [{"q": "a likely interview question for this role", "tip": "1-2 sentences on how to answer from the resume"}] (6 items), '
            '"gaps": [{"gap": "a skill the job asks for that the resume lacks", "say": "an honest 1-2 sentence way to address it"}]}')


@app.post("/api/jobs/<jid>/prep")
def job_prep(jid):
    d = udb()
    r = d.execute("select title,company,description,parsed from jobs where id=?", (jid,)).fetchone()
    if not r:
        abort(404)
    meta = json.loads(r[3] or "{}")
    if meta.get("prep"):
        return jsonify(ok=True, prep=meta["prep"])
    master = read_json(H() / "master_resume.json", {})
    user = (f"RESUME:\n{json.dumps(master)}\n\nKNOWN GAPS: {json.dumps(meta.get('gaps') or [])}\n\n"
            f"JOB: {r[0]} at {r[1]}\n{(r[2] or '')[:6000]}")
    try:
        out = urouter(d).json("fast", PREP_SYS, user, max_tokens=6000)
    except AllBusy:
        return jsonify(ok=False, msg="Your AI keys are used up for now. Try again after the daily reset."), 429
    except Exception as e:
        app.logger.warning("prep failed for %s: %s", jid, e)
        return jsonify(ok=False, msg="Couldn’t write interview prep right now. Try again."), 502
    prep = {"company": str(out.get("company") or "").strip(),
            "questions": [{"q": str(x.get("q", "")).strip(), "tip": str(x.get("tip", "")).strip()}
                          for x in (out.get("questions") or []) if isinstance(x, dict) and x.get("q")][:8],
            "gaps": [{"gap": str(x.get("gap", "")).strip(), "say": str(x.get("say", "")).strip()}
                     for x in (out.get("gaps") or []) if isinstance(x, dict) and x.get("gap")][:6]}
    if not prep["questions"]:
        return jsonify(ok=False, msg="Couldn’t write interview prep right now. Try again."), 502
    meta["prep"] = prep
    _save_meta(d, jid, meta)
    return jsonify(ok=True, prep=prep)


@app.get("/api/jobs/<jid>/description")
def job_description(jid):
    """The full saved description; the job list only carries the first part of it."""
    r = udb().execute("select description from jobs where id=?", (jid,)).fetchone()
    if not r:
        abort(404)
    return jsonify(ok=True, description=r[0] or "")


@app.post("/api/jobs/<jid>/messages")
def job_messages(jid):
    """Cover note and recruiter message, written the first time someone opens a job's Messages tab
    (not for every job during a search), then saved."""
    d = udb()
    r = d.execute("select title,company,description,parsed from jobs where id=?", (jid,)).fetchone()
    if not r:
        abort(404)
    meta = json.loads(r[3] or "{}")
    have = meta.get("cover_note") or meta.get("outreach")
    want = [k for k in ((request.json or {}).get("keys") or KIT_KEYS) if k in MSG_FIELDS]
    keys = [k for k in want if not meta.get(k) and not (have and k in ("cover_note", "outreach"))]
    done = lambda: jsonify(ok=True, **{k: meta.get(k) for k in MSG_FIELDS})
    if not keys:
        return done()
    master = read_json(H() / "master_resume.json", {})
    import resume_builder as rb
    allowed = rb._nums(rb._master_text(master))
    user = (f"RESUME:\n{json.dumps(master)}\n\nTAILORED SUMMARY: {meta.get('summary') or ''}\n\n"
            f"JOB: {r[0]} at {r[1]}\n{(r[2] or '')[:5000]}")
    try:
        router = urouter(d)
        for attempt in range(2):
            out = router.json("fast", msg_sys(keys), user + ("\n\nUse no numbers." if attempt else ""), max_tokens=6000)
            got = {k: str(out.get(k) or "").strip() for k in keys}
            if all(got.values()) and not (rb._nums(" ".join(got.values())) - allowed):
                break
        else:
            return jsonify(ok=False, msg="Couldn’t write texts that only use facts from your resume. Try again."), 502
    except AllBusy:
        return jsonify(ok=False, msg="Your AI keys are used up for now. Try again after the daily reset."), 429
    except Exception as e:
        app.logger.warning("messages failed for %s: %s", jid, e)
        return jsonify(ok=False, msg="Couldn’t write messages right now. Try again."), 502
    if "outreach" in got:
        got["outreach"] = got["outreach"][:300]
    meta.update(got)
    d.execute("update jobs set parsed=? where id=?", (json.dumps(meta), jid))
    d.commit()
    return done()


def tailored(meta):
    """Did tailoring change anything worth downloading: a reworded bullet or a rewritten summary."""
    if any(b["text"] != b["original"] for p in meta.get("projects", []) for b in p["bullets"]):
        return True
    s = (meta.get("summary") or "").strip()
    if not s:
        return False
    master = read_json(H() / "master_resume.json", {})
    return s not in [v.strip() for v in (master.get("summaries") or {}).values()]


@app.get("/api/logo/<name>")
def logo(name):
    if not re.fullmatch(r"[0-9a-f]{16}\.(png|jpg|webp|gif)", name):
        abort(404)
    return send_from_directory(H() / "logos", name, max_age=30 * 86400)


@app.get("/api/jobs/<jid>/resume")
def resume(jid):
    r = udb().execute("select materials, company from jobs where id=?", (jid,)).fetchone()
    if not r or not r[0]:
        abort(404)
    p = Path(r[0])
    if "output" in p.parts:  # saved paths may come from another machine; find the file in this user's output folder
        p = H() / Path(*p.parts[p.parts.index("output"):])
    p = p.resolve()
    if not p.is_relative_to(H().resolve()) or not p.exists():
        abort(404)
    name = resume_filename(r[1])
    if request.args.get("format") == "pdf":
        import resume_pdf
        pdf = p.with_suffix(".pdf")
        if not pdf.exists() or pdf.stat().st_mtime < p.stat().st_mtime:
            try:
                resume_pdf.docx_to_pdf(p, pdf)
            except Exception as e:
                app.logger.warning("PDF conversion failed for %s: %s", p.name, e)
                abort(500)
        return send_file(pdf, as_attachment=True, download_name=name[:-5] + ".pdf", mimetype="application/pdf")
    return send_file(p, as_attachment=True, download_name=name)


def resume_filename(company=""):
    """'First_Last_Resume.docx' from the name on this user's own resume, else their account name."""
    name = (read_json(H() / "master_resume.json", {}).get("name") or g.user.get("name") or "").strip()
    if "@" in name:
        name = ""
    if name.isupper():  # "YASH SINGH" -> "Yash Singh"
        name = name.title()
    clean = re.sub(r"[^\w\s\-.']", "", name, flags=re.UNICODE)
    clean = re.sub(r"\s+", "_", clean).strip("._-")[:60]
    co = re.sub(r"\s+", "_", re.sub(r"[^\w\s\-.&']", "", company or "", flags=re.UNICODE)).strip("._-")[:40]
    stem = f"{clean}_Resume" if clean else "Resume"
    return f"{stem}_{co}.docx" if co else f"{stem}.docx"


# ---------------- resume upload ----------------
@app.post("/api/resume/import")
def resume_upload():
    """Reads the file now (fast) and turns it into the resume bank in the background, so setup can go on.
    The page checks /api/resume/import/status until it is done."""
    f = request.files.get("file")
    if not f:
        return jsonify(ok=False, msg="Choose a file"), 400
    d, cfg, home = udb(), ucfg(), H()
    r = urouter(d, cfg)
    shared_path = sharing()[0]
    if not any(k != "none" for p in r.providers.values() for k in p["keys"]):
        # no AI key of their own yet: reading a resume uses the inviting admin's keys (one quick call),
        # so setup can go on and the member can add keys later
        shared_path = _reader_db()
        if not shared_path:
            return jsonify(ok=False, msg="Add an AI key in Settings first. It is used to read your resume."), 400
    try:
        text = ri.extract_text(f.filename, f.read())
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)[:300]), 400
    except Exception as e:
        return jsonify(ok=False, msg="Could not read the file: " + str(e)[:200]), 400
    if len(re.sub(r"\s+", " ", text).strip()) < 200:
        return jsonify(ok=False, msg="Could not read enough text from this file. If it is a scanned image, "
                                     "upload a DOCX or text version."), 400
    st = home / "resume_import.json"
    cur = read_json(st, {})
    if cur.get("state") == "running" and time.time() - cur.get("started", 0) < 300:
        return jsonify(ok=False, msg="Your resume is still being read."), 409
    st.write_text(json.dumps({"state": "running", "started": time.time()}))
    threading.Thread(target=_import_resume, args=(home, cfg, shared_path, text), daemon=True).start()
    return jsonify(ok=True, started=True)


def _reader_db():
    """Database of an admin whose AI keys may read this member's resume: whoever invited them, else any admin."""
    u = accounts.get_user(g.user["id"]) or {}
    cands = [u.get("sponsor_id")] + [x["id"] for x in accounts.list_users() if x.get("is_admin")]
    for uid in cands:
        if not uid or uid == g.user["id"]:
            continue
        a = accounts.get_user(uid)
        p = accounts.user_home(uid) / "state.db"
        if a and a.get("is_admin") and a.get("active", 1) and p.exists() and any(pr != "apify" for _, pr, _ in get_keys(connect(p))):
            return p
    return None


@app.get("/api/resume/import/status")
def resume_import_status():
    st = read_json(H() / "resume_import.json", {})
    if st.get("state") == "running" and time.time() - st.get("started", 0) > 300:
        st = {"state": "error", "msg": "Reading your resume took too long. Try again."}
    return jsonify(st or {"state": "none"})


def _import_resume(home, cfg, shared_path, text):
    """Background part of an import. Uses its own database connection (this runs outside the request)."""
    st = home / "resume_import.json"
    try:
        d = connect(home / "state.db")
        r = Router(cfg, d, env={}, shared_db=connect(shared_path) if shared_path else None)
        master, prof = ri.convert(r, text)
        path = home / "master_resume.json"
        if path.exists():
            shutil.copy(path, path.with_name(path.name + ".bak"))
        path.write_text(json.dumps(master, indent=2, ensure_ascii=False))
        d.execute("insert or replace into settings values('resume_profile',?)", (json.dumps(prof),))
        d.commit()
        filled = []  # only fill in settings the user has not set yet
        p = cfg.setdefault("profile", {})
        if not (p.get("summary") or "").strip() and prof.get("summary"):
            p["summary"] = prof["summary"]; filled.append("profile summary")
        fl = cfg.setdefault("filters", {})
        if not fl.get("title_include") and prof.get("title_keywords"):
            fl["title_include"] = [str(x).lower() for x in prof["title_keywords"]][:20]; filled.append("job title filters")
        (home / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=120))
        s = apify_settings(d, cfg)
        if not s.get("searchQueries") and prof.get("job_titles"):
            s["searchQueries"] = [str(x) for x in prof["job_titles"]][:8]; filled.append("job titles to search")
        if not s.get("locations") and prof.get("locations"):
            s["locations"] = [str(x) for x in prof["locations"]][:5]; filled.append("locations")
        save_apify(d, s)
        n = sum(len(pr["bullets"]) for e in master["experience"] for pr in e["projects"])
        st.write_text(json.dumps({"state": "done", "finished": time.time(),
                                  "msg": f"Read {len(master['experience'])} roles and {n} bullet points. Please check them below."
                                  + (f" Also filled in: {', '.join(filled)} (see Settings)." if filled else "")}))
    except (ValueError, AllBusy) as e:
        st.write_text(json.dumps({"state": "error", "msg": str(e)[:300]}))
    except Exception as e:
        app.logger.warning("resume import failed: %s", e)
        st.write_text(json.dumps({"state": "error", "msg": "Could not read the resume: " + str(e)[:200]}))


@app.post("/api/resume/add")
def resume_add():
    """Merges pasted notes or a long list of everything you have done into the resume bank (adds only)."""
    text = (request.json or {}).get("text") or ""
    cfg, home = ucfg(), H()
    if len(text.strip()) < 40:
        return jsonify(ok=False, msg="Paste a bit more about your work first."), 400
    shared_path = sharing()[0]
    st = home / "resume_import.json"
    cur = read_json(st, {})
    if cur.get("state") == "running" and time.time() - cur.get("started", 0) < 300:
        return jsonify(ok=False, msg="Your resume is still being read."), 409
    st.write_text(json.dumps({"state": "running", "started": time.time()}))
    threading.Thread(target=_add_resume, args=(home, cfg, shared_path, text), daemon=True).start()
    return jsonify(ok=True, started=True)


def _add_resume(home, cfg, shared_path, text):
    st = home / "resume_import.json"
    try:
        d = connect(home / "state.db")
        r = Router(cfg, d, env={}, shared_db=connect(shared_path) if shared_path else None)
        add = ri.convert_dump(r, text)
        path = home / "master_resume.json"
        master = read_json(path, {}) or {}
        if path.exists():
            shutil.copy(path, path.with_name(path.name + ".bak"))
        n = ri.merge(master, add)
        path.write_text(json.dumps(master, indent=2, ensure_ascii=False))
        bits = [f"{v} {k if v != 1 else k[:-1]}" for k, v in n.items() if v]
        st.write_text(json.dumps({"state": "done", "finished": time.time(),
                                  "msg": ("Added " + ", ".join(bits) + ". Please check them below.") if bits
                                  else "Nothing new found: everything is already in your resume."}))
    except Exception as e:
        st.write_text(json.dumps({"state": "error", "msg": "Could not add this: " + str(e)[:200]}))


# ---------------- confirmed skills ("Have you used X?") ----------------
@app.get("/api/facts")
def facts_get():
    """Confirmed skills, and the skills your jobs keep asking for that you haven't answered about."""
    d, home = udb(), H()
    answered = facts_mod.answered(home)
    counts, names = {}, {}
    for (parsed,) in d.execute("select parsed from jobs where status in ('ready','applied','interview') "
                               "and not coalesce(archived,0)"):
        for k in _questions(json.loads(parsed or "{}"), answered):
            kk = facts_mod.key(k)
            counts[kk] = counts.get(kk, 0) + 1
            names.setdefault(kk, k)
    asked = sorted(({"skill": names[k], "jobs": n} for k, n in counts.items()), key=lambda x: -x["jobs"])[:20]
    master = read_json(home / "master_resume.json", {})
    places = [e.get("title") or e.get("company") or "" for e in master.get("experience") or []]
    return jsonify(facts=facts_mod.load(home), asked=asked, places=[p for p in places if p])


@app.post("/api/facts")
def facts_save():
    b = request.json or {}
    skill, level = str(b.get("skill") or "").strip(), b.get("level")
    import resume_builder as rb
    if not skill or level not in facts_mod.LEVELS + ("remove",) or rb.CRED.search(skill):
        return jsonify(ok=False, msg="That can’t be saved as a skill."), 400
    home = H()
    where = b.get("where")
    if level in ("work", "project") and not where:  # no extra question: the current role, or the projects section
        exp = read_json(home / "master_resume.json", {}).get("experience") or []
        roles = [e.get("title") or e.get("company") for e in exp if (e.get("title") or "") != "Projects"]
        where = (roles[0] if level == "work" and roles else "Projects") or ""
    facts_mod.upsert(home, skill, level, where, b.get("note"), b.get("job"))
    updated = 0
    if level in ("work", "project", "little"):  # every resume that asks for this skill gets it now, for free
        d = udb()
        for jid, parsed in d.execute("select id, parsed from jobs where status in ('ready','applied','interview') "
                                     "and materials is not null and not coalesce(archived,0)").fetchall():
            if any(facts_mod.key(k) == facts_mod.key(skill) for k in json.loads(parsed or "{}").get("keywords_missing") or []):
                try:
                    updated += bool(_apply_facts(d, home, jid))
                except Exception as e:
                    app.logger.warning("couldn't update job %s with %s: %s", jid, skill, e)
    return jsonify(ok=True, updated=updated)


@app.post("/api/jobs/<jid>/apply-facts")
def apply_facts(jid):
    added = _apply_facts(udb(), H(), jid)
    if added is None:
        abort(404)
    return jsonify(ok=True, added=added)


def _apply_facts(d, home, jid):
    """Free update: put this job's confirmed skills on its resume (Key Skills, or Familiar With) without any AI call.
    Returns the skills added, or None if the job has no resume file."""
    r = d.execute("select materials, parsed from jobs where id=?", (jid,)).fetchone()
    if not r or not r[0]:
        return None
    meta = json.loads(r[1] or "{}")
    p = Path(r[0])
    p = home / Path(*p.parts[p.parts.index("output"):]) if "output" in p.parts else p
    if not p.exists():
        return None
    fx = {facts_mod.key(f["skill"]): f for f in facts_mod.load(home)}
    missing = meta.get("keywords_missing") or []
    yes = [k for k in missing if fx.get(facts_mod.key(k), {}).get("level") in ("work", "project")]
    little = [k for k in missing if fx.get(facts_mod.key(k), {}).get("level") == "little"]
    if not yes and not little:
        return []
    from docx import Document
    import resume_builder as rb
    paras = [x.text for x in Document(str(p)).paragraphs]
    i = {t: paras.index(t) for t in ("SUMMARY", "SKILLS", "EXPERIENCE") if t in paras}
    skills = {}
    for line in paras[i["SKILLS"] + 1:i["EXPERIENCE"]]:
        cat, _, items = line.partition(": ")
        skills[cat] = [x.strip() for x in items.split(", ") if x.strip()]
    have = {x.lower() for v in skills.values() for x in v}
    if yes:
        skills["Key Skills"] = list(dict.fromkeys((skills.get("Key Skills") or []) + [k for k in yes if k.lower() not in have]))
        skills = {"Key Skills": skills.pop("Key Skills"), **skills}
    if little:
        fam = skills.pop("Familiar With", [])
        skills["Familiar With"] = list(dict.fromkeys(fam + [k for k in little if k.lower() not in have]))
    master = facts_mod.merge(read_json(home / "master_resume.json", {}), facts_mod.load(home))
    rb.build_docx(master, {"headline": meta.get("headline") or paras[1], "summary": " ".join(paras[i["SUMMARY"] + 1:i["SKILLS"]]).strip(),
                           "skills": skills, "projects": meta.get("projects") or []}, p)
    p.with_suffix(".pdf").unlink(missing_ok=True)
    added = yes + little
    meta["keywords_matched"] = list(dict.fromkeys((meta.get("keywords_matched") or []) + added))
    meta["keywords_missing"] = [k for k in missing if k not in added]
    meta["key_skills"] = skills.get("Key Skills", [])
    meta["from_answers"] = list(dict.fromkeys((meta.get("from_answers") or []) + added))
    d.execute("update jobs set parsed=? where id=?", (json.dumps(meta), jid))
    d.commit()
    return added


RETAILOR = {}


@app.post("/api/jobs/<jid>/retailor")
def retailor(jid):
    """Rewrite one job's resume with AI (one call), so confirmed skills can go into the right bullets."""
    uid, home = g.user["id"], H()
    if run_state(uid, home).get("running"):
        return jsonify(ok=False, msg="Wait for your search to finish, then try again."), 409
    p = RETAILOR.get((uid, jid))
    if p and p.poll() is None:
        return jsonify(ok=False, msg="This resume is already being rewritten."), 409
    env = {k: v for k, v in os.environ.items() if not (k.endswith("_KEYS") or k in ("APIFY_TOKEN", "SECRET_KEY"))}
    env.update(JOBAGENT_HOME=str(home), PYTHONUNBUFFERED="1")
    shared_path = sharing()[0]
    if shared_path:
        env["JOBAGENT_SHARED_DB"] = str(shared_path)
    RETAILOR[(uid, jid)] = subprocess.Popen([sys.executable, str(CODE / "pipeline.py"), "retailor", jid], env=env,
                                            cwd=str(CODE), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return jsonify(ok=True)


ADDING = {}


@app.post("/api/jobs/add")
def add_job():
    """A job the user found themselves: saved, scored and given a tailored resume like a searched job."""
    import hashlib
    from datetime import date
    uid, home = g.user["id"], H()
    b = request.get_json(silent=True) or {}
    f = {k: str(b.get(k) or "").strip()[:7000 if k == "description" else 500]
         for k in ("title", "company", "location", "url", "apply_url", "company_url", "description")}
    if not (f["title"] and f["company"]):
        return jsonify(ok=False, msg="Add the job title and company."), 400
    if len(f["description"]) < 80:
        return jsonify(ok=False, msg="Paste the full job description."), 400
    if run_state(uid, home).get("running"):
        return jsonify(ok=False, msg="Wait for your search to finish, then try again."), 409
    if not (read_json(home / "master_resume.json", {}) or {}).get("experience"):
        return jsonify(ok=False, msg="Upload your resume first."), 400
    jid = "m" + hashlib.sha1(f"{f['company']}|{f['title']}|{f['url']}|{time.time()}".encode()).hexdigest()[:11]
    if re.fullmatch(r"[^\s@/:]+@[^\s@/]+\.[^\s@/]+", f["apply_url"]):  # a bare email address means apply by email
        f["apply_url"] = "mailto:" + f["apply_url"]
    links = {k: f[k] for k in ("apply_url", "company_url") if f[k]}
    d = udb()
    d.execute("insert into jobs(id,url,title,company,location,source,posted,description,status,links) "
              "values(?,?,?,?,?,?,?,?,?,?)",
              (jid, f["url"] or f["apply_url"], f["title"], f["company"], f["location"], "added",
               str(date.today()), f["description"], "adding", json.dumps(links)))
    d.commit()
    env = {k: v for k, v in os.environ.items() if not (k.endswith("_KEYS") or k in ("APIFY_TOKEN", "SECRET_KEY"))}
    env.update(JOBAGENT_HOME=str(home), PYTHONUNBUFFERED="1")
    shared_path = sharing()[0]
    if shared_path:
        env["JOBAGENT_SHARED_DB"] = str(shared_path)
    ADDING[(uid, jid)] = subprocess.Popen([sys.executable, str(CODE / "pipeline.py"), "addjob", jid], env=env,
                                          cwd=str(CODE), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return jsonify(ok=True, id=jid)


@app.get("/api/jobs/add/<jid>")
def add_job_status(jid):
    p = ADDING.get((g.user["id"], jid))
    if p and p.poll() is None:
        return jsonify(running=True)
    r = udb().execute("select status from jobs where id=?", (jid,)).fetchone()
    return jsonify(running=False, status=r[0] if r else None)


@app.get("/api/jobs/<jid>/retailor")
def retailor_status(jid):
    p = RETAILOR.get((g.user["id"], jid))
    return jsonify(running=bool(p and p.poll() is None))


# ---------------- setup questions ----------------
# A few multiple-choice answers decide most settings: level -> experience limit and title words to skip,
# where -> search locations and the relocation answer, and so on. Suggestions come from the resume.
SENIOR = ["senior", "sr", "sr.", "lead", "principal", "staff", "head", "director", "vp", "vice president",
          "manager", "architect"]
LEVELS = {  # max years a job may ask for, and title words that mean the job is above or below this level
    "fresher": (1, SENIOR), "early": (3, SENIOR),
    "mid": (6, ["principal", "staff", "head", "director", "vp", "vice president", "intern", "internship",
                "trainee", "fresher"]),
    "senior": (None, ["intern", "internship", "trainee", "fresher", "junior", "jr"]),
}
AVOID = {"unpaid": ["unpaid"], "commission": ["commission only", "commission-only"],
         "agency": ["staffing agency", "recruitment agency"], "night": ["night shift", "rotational shift"]}


def _profile(d):
    r = d.execute("select v from settings where k='resume_profile'").fetchone()
    return json.loads(r[0]) if r else {}


@app.get("/api/setup/prefs")
def setup_prefs_get():
    """Suggested answers (from the resume) or the user's saved answers."""
    d = udb()
    prof, saved = _profile(d), d.execute("select v from settings where k='prefs'").fetchone()
    if saved:
        out = json.loads(saved[0])
    else:
        y = prof.get("years_experience")
        y = float(y) if isinstance(y, (int, float)) else None
        out = {"level": None if y is None else "fresher" if y < 1 else "early" if y < 3 else "mid" if y < 6 else "senior",
               "job_type": "fulltime", "titles": [], "where": "nearby", "work_mode": "any", "start": "immediate",
               "expected": "", "current": "", "authorization": "citizen", "avoid": ["unpaid", "commission"],
               "posted": "week", "max_jobs": 200}
    titles = list(dict.fromkeys((out.get("titles") or []) + (apify_settings(d).get("searchQueries") or [])
                                + [str(x) for x in prof.get("job_titles") or []]))
    return jsonify(prefs=out, suggested_titles=titles[:14], city=prof.get("city") or "",
                   country=prof.get("country") or "", nearby=prof.get("nearby_cities") or [])


@app.post("/api/setup/prefs")
def setup_prefs_save():
    b = request.json or {}
    d, cfg, prof = udb(), ucfg(), _profile(udb())
    level, jt = b.get("level") if b.get("level") in LEVELS else "early", b.get("job_type") or "fulltime"
    titles = [str(t).strip()[:60] for t in b.get("titles") or [] if str(t).strip()][:8]
    if not titles:
        return jsonify(ok=False, msg="Pick at least one role."), 400
    city, country = (prof.get("city") or "").strip(), (prof.get("country") or "").strip()
    near = [str(c).strip() for c in prof.get("nearby_cities") or [] if str(c).strip()]
    place = lambda c: f"{c}, {country}" if country and country.lower() not in c.lower() else c
    where = b.get("where") or "nearby"
    if where == "city" and city:
        locs, pri = [place(city)], [city]
    elif where == "nearby" and city:
        locs, pri = [place(c) for c in [city] + near][:5], [city] + near
    else:  # anywhere in the country, or remote
        locs, pri = [country or "Worldwide"], ([] if where == "remote" else [city] + near if city else [])
    extra = [str(c).strip()[:60] for c in b.get("cities") or [] if str(c).strip()][:5]  # cities the user added
    if extra and where != "remote":
        locs = list(dict.fromkeys(locs + [place(c) for c in extra]))[:8]
        pri = list(dict.fromkeys(pri + extra))
    mode = "remote" if where == "remote" else b.get("work_mode") if b.get("work_mode") in ("remote", "hybrid", "onsite") else "any"

    # searches: the chosen titles; internships add "<title> Intern" for the top titles
    queries = list(titles)
    if jt in ("internship", "both"):
        queries += [f"{t} Intern" for t in titles[:3] if "intern" not in t.lower()]
    s = apify_settings(d, cfg)
    posted = b.get("posted") if b.get("posted") in ("24h", "week", "month") else "week"
    max_jobs = max(20, min(1000, int(b.get("max_jobs") or 200)))
    s.update(searchQueries=queries[:10], locations=locs, workType=mode, postedWithin=posted, maxJobs=max_jobs)
    save_apify(d, s)

    years, exclude = LEVELS[level]
    exclude = list(exclude)
    if jt == "fulltime":
        exclude += ["intern", "internship"]
    if jt == "internship":
        exclude = [x for x in exclude if x not in ("intern", "internship", "trainee")]
    words = {w for t in titles for w in re.findall(r"[a-z][a-z+#.]*", t.lower()) if len(w) > 1}
    include = list(dict.fromkeys([str(k).lower() for k in prof.get("title_keywords") or []] +
                                 [w for w in words if w not in ("and", "of", "the", "for", "intern", "junior", "senior")]))
    fl = cfg.setdefault("filters", {})
    fl.update(title_include=include[:30], title_exclude=exclude, max_age_days=7)
    pf = cfg.setdefault("profile", {})
    pf.update(max_years_required=years, priority_locations=[c.lower() for c in pri],
              work_modes=["remote"] if mode == "remote" else [mode] if mode != "any" else ["on-site", "hybrid", "remote"],
              dealbreakers=[x for k in b.get("avoid") or [] for x in AVOID.get(k, [])] +
              [str(x).strip().lower()[:60] for x in b.get("avoid_custom") or [] if str(x).strip()][:10])
    if not (pf.get("summary") or "").strip() and prof.get("summary"):
        pf["summary"] = prof["summary"]
    (H() / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=120))

    # screening answers
    ap = H() / "answers.yaml"
    ans = yaml.safe_load(ap.read_text()) if ap.exists() else {}
    ans = ans if isinstance(ans, dict) else {}
    st = str(b.get("start") or "immediate")
    days = st if st.isdigit() else ""
    lpa = lambda v: f"{v} LPA" if str(v).strip() and country.lower() == "india" else (str(v).strip() if str(v).strip() else "")
    ans.update(
        notice_period=f"{days} days" if days else "Immediate",
        earliest_start_date=f"Within {days} days of an offer" if days else "Immediately",
        expected_salary=lpa(b.get("expected")) or "Negotiable",
        current_salary=lpa(b.get("current")) or "Prefer not to disclose",
        work_authorization=(f"Authorized to work in {country}" if country else "Authorized to work in this country")
        if b.get("authorization") != "sponsor" else "Will need visa sponsorship",
        open_to_relocation={"city": f"Prefer roles in {city or 'my city'}",
                            "nearby": f"Open to {', '.join(([city] + near)[:4])}" if city else "Open to nearby cities",
                            "country": f"Yes, anywhere in {country or 'the country'}",
                            "remote": "Looking for remote roles"}.get(where, ""))
    links = {k: v for k, v in (prof.get("links") or {}).items() if v}
    if links and not any((ans.get("links") or {}).values() if isinstance(ans.get("links"), dict) else [ans.get("links")]):
        ans["links"] = {"linkedin": links.get("linkedin", ""), "website": links.get("github", ""),
                        "portfolio": links.get("portfolio", "")}
    if str(ans.get("why_looking") or "TODO").strip() in ("", "TODO") and prof.get("why_looking"):
        ans["why_looking"] = prof["why_looking"]
    ap.write_text(yaml.safe_dump(ans, sort_keys=False, allow_unicode=True, width=120))

    d.execute("insert or replace into settings values('prefs',?)", (json.dumps({**b, "titles": titles}),))
    d.commit()
    return jsonify(ok=True, searches=queries[:10], locations=locs, work_type=mode, max_years=years, exclude=exclude,
                   posted=posted, max_jobs=max_jobs,
                   answers={k: ans.get(k) for k in ("notice_period", "expected_salary", "work_authorization",
                                                    "open_to_relocation", "why_looking")})


# ---------------- editable files ----------------
FILES = {"config": "config.yaml", "answers": "answers.yaml", "resume": "master_resume.json"}


@app.route("/api/file/<name>", methods=["GET", "POST"])
def edit_file(name):
    """Read/write the user's editable data files as JSON. A .bak of the previous version is kept."""
    if name not in FILES:
        abort(404)
    path = H() / FILES[name]
    is_json = path.suffix == ".json"
    load = lambda: (json.loads(path.read_text()) if is_json else yaml.safe_load(path.read_text())) or {}
    if request.method == "GET":
        data = load()
        if name == "config":
            data.get("sources", {}).pop("apify", None)  # edited under Settings → Job search
        return jsonify(data)
    data = request.json
    if not isinstance(data, dict):
        return jsonify(ok=False, msg="Expected an object")
    if name == "config":
        old = load()
        data.setdefault("sources", {})["apify"] = old.get("sources", {}).get("apify", [])
        if not g.user["is_admin"]:  # AI requests may only go to the standard provider addresses
            bad = [n for n, p in (data.get("providers") or {}).items() if p.get("base_url") not in TEMPLATE_URLS]
            if bad:
                return jsonify(ok=False, msg=f"Provider address not allowed for: {', '.join(bad)}")
    if path.exists():
        shutil.copy(path, path.with_name(path.name + ".bak"))
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) if is_json
                    else yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120))
    return jsonify(ok=True, msg="Saved")


if __name__ == "__main__":
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8765"))
    if not accounts.list_users():
        print("\nNo accounts yet. Create the first admin with:\n  python manage.py invite you@example.com --admin\n"
              "and open the printed link.\n")
    if host == "127.0.0.1":
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    app.run(host=host, port=port, debug=False, threaded=True)
