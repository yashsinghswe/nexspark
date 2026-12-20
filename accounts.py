"""User accounts, invites and per-user workspaces.

Every user gets a private folder under DATA/users/<id>/ holding their own state.db (jobs, AI keys,
Apify token, usage), config.yaml, master_resume.json, answers.yaml and output/. Nothing is shared."""
import hashlib, os, secrets, shutil, sqlite3, time
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash

from store import CODE, DATA, add_key, connect, encrypt_existing, load_apify, save_apify

INVITE_DAYS = 7
RESET_MINUTES = 60
MIN_PASSWORD = 8
FILES = ("config.yaml", "answers.yaml", "master_resume.json")


def db():
    DATA.mkdir(parents=True, exist_ok=True)
    d = sqlite3.connect(DATA / "app.db", timeout=30)
    d.row_factory = sqlite3.Row
    d.executescript("""
    create table if not exists users(id integer primary key autoincrement, email text unique not null, name text,
      pw text not null, is_admin integer default 0, active integer default 1, created real);
    create table if not exists invites(token text primary key, email text, is_admin integer default 0,
      created real, created_by integer, used real, copy_from text);
    create table if not exists activity(id integer primary key autoincrement, ts real, user_id integer, email text,
      kind text, action text, detail text, ip text);
    create table if not exists access_requests(id integer primary key autoincrement, ts real, name text, email text,
      link text, reason text, ip text, status text default 'new');
    create index if not exists activity_ts on activity(ts);
    create index if not exists activity_user on activity(user_id, ts);
    create table if not exists resets(hash text primary key, user_id integer, created real, used real);""")
    # sharing: an admin can let an invited user run searches with the admin's AI keys and/or Apify token
    for t, col in (("invites", "share_ai integer default 0"), ("invites", "share_apify integer default 0"),
                   ("users", "sponsor_id integer"), ("users", "share_ai integer default 0"),
                   ("users", "share_apify integer default 0"), ("users", "last_login real"),
                   ("users", "pw_ver integer default 0"), ("access_requests", "resume text"),
                   ("users", "terms_accepted real"), ("users", "terms_version text")):
        try:
            d.execute(f"alter table {t} add column {col}")
        except sqlite3.OperationalError:
            pass  # column already there
    return d


def user_home(uid):
    return DATA / "users" / str(int(uid))


def make_workspace(uid, copy_from=None):
    """Create a user's folder from the neutral templates, or copy an existing single-user install."""
    h = user_home(uid)
    h.mkdir(parents=True, exist_ok=True)
    src = Path(copy_from) if copy_from else CODE / "templates"
    for f in FILES:
        if not (h / f).exists():
            shutil.copy(src / f, h / f)
    if copy_from:
        if (src / "state.db").exists() and not (h / "state.db").exists():
            shutil.copy(src / "state.db", h / "state.db")
            d = connect(h / "state.db")
            # resume files move with the data; point saved paths at the new folder
            d.execute("update jobs set materials=replace(materials, ?, ?) where materials is not null",
                      (str(src / "output"), str(h / "output")))
            d.commit()
        if (src / "output").exists() and not (h / "output").exists():
            shutil.copytree(src / "output", h / "output")
        _import_env_keys(src, h)
    d = connect(h / "state.db")
    encrypt_existing(d)
    d.close()
    return h


def _import_env_keys(src, h):
    """Keys that lived in the old .env become saved keys of this user (multi-user runs ignore .env)."""
    env = src / ".env"
    if not env.exists():
        return
    import yaml
    from dotenv import dotenv_values
    vals = dotenv_values(env)
    cfg = yaml.safe_load((h / "config.yaml").read_text())
    d = connect(h / "state.db")
    for name, p in (cfg.get("providers") or {}).items():
        for k in [x.strip() for x in (vals.get(p.get("keys_env", "")) or "").split(",") if x.strip()]:
            add_key(d, name, k, "from .env")
    tok = vals.get("APIFY_TOKEN")
    if tok and "your_" not in tok:
        add_key(d, "apify", tok, "from .env")
    d.commit()


def create_user(email, name, password, is_admin=False, copy_from=None):
    email = email.strip().lower()
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters")
    d = db()
    if d.execute("select 1 from users where email=?", (email,)).fetchone():
        raise ValueError("An account with this email already exists")
    cur = d.execute("insert into users(email,name,pw,is_admin,created) values(?,?,?,?,?)",
                    (email, name.strip() or email, generate_password_hash(password), int(is_admin), time.time()))
    d.commit()
    make_workspace(cur.lastrowid, copy_from)
    return cur.lastrowid


def authenticate(email, password):
    d = db()
    r = d.execute("select * from users where email=? and active=1", ((email or "").strip().lower(),)).fetchone()
    if r and check_password_hash(r["pw"], password or ""):
        d.execute("update users set last_login=? where id=?", (time.time(), r["id"]))
        d.commit()
        return dict(r)
    check_password_hash(generate_password_hash("x"), "y")  # similar timing whether or not the email exists
    return None


def get_user(uid):
    r = db().execute("select id,email,name,is_admin,active,sponsor_id,share_ai,share_apify from users where id=?", (uid,)).fetchone()
    return dict(r) if r and r["active"] else None


def create_invite(email, is_admin=False, by=None, copy_from=None, share_ai=False, share_apify=False):
    """copy_from is only settable from manage.py: it moves an existing single-user install into the new account."""
    tok = secrets.token_urlsafe(24)
    d = db()
    d.execute("insert into invites(token,email,is_admin,created,created_by,used,copy_from,share_ai,share_apify) "
              "values(?,?,?,?,?,null,?,?,?)",
              (tok, (email or "").strip().lower(), int(is_admin), time.time(), by, copy_from, int(share_ai), int(share_apify)))
    d.commit()
    return tok


def check_invite(tok):
    r = db().execute("select * from invites where token=? and used is null", (tok,)).fetchone()
    if not r or time.time() - r["created"] > INVITE_DAYS * 86400:
        return None
    return dict(r)


def accept_invite(tok, email, name, password):
    inv = check_invite(tok)
    if not inv:
        raise ValueError("This invite link is invalid, used or expired. Ask for a new one.")
    email = (inv["email"] or email or "").strip().lower()
    if "@" not in email:
        raise ValueError("Enter a valid email")
    uid = create_user(email, name, password, bool(inv["is_admin"]), inv.get("copy_from"))
    d = db()
    d.execute("update invites set used=? where token=?", (time.time(), tok))
    if inv.get("created_by") and (inv.get("share_ai") or inv.get("share_apify")):
        d.execute("update users set sponsor_id=?, share_ai=?, share_apify=? where id=?",
                  (inv["created_by"], int(inv.get("share_ai") or 0), int(inv.get("share_apify") or 0), uid))
    d.commit()
    return uid


def list_users():
    return [dict(r) for r in db().execute(
        "select id,email,name,is_admin,active,created,sponsor_id,share_ai,share_apify,last_login from users order by id")]


def set_sharing(uid, sponsor_id, share_ai, share_apify):
    d = db()
    d.execute("update users set sponsor_id=?, share_ai=?, share_apify=? where id=?",
              (sponsor_id if (share_ai or share_apify) else None, int(share_ai), int(share_apify), uid))
    d.commit()


def sponsor_of(user):
    """(sponsor user dict, share_ai, share_apify) if this user may use an active admin's keys, else (None, False, False)."""
    if not user or not user.get("sponsor_id") or not (user.get("share_ai") or user.get("share_apify")):
        return None, False, False
    sp = get_user(user["sponsor_id"])
    if not sp or not sp["is_admin"]:
        return None, False, False
    return sp, bool(user["share_ai"]), bool(user["share_apify"])


def list_invites():
    return [dict(r) for r in db().execute(
        "select token,email,is_admin,created,share_ai,share_apify from invites where used is null and created>? order by created desc",
        (time.time() - INVITE_DAYS * 86400,))]


def set_active(uid, active):
    d = db()
    d.execute("update users set active=? where id=?", (int(active), uid))
    d.commit()


def revoke_invite(tok):
    d = db()
    d.execute("delete from invites where token=? and used is null", (tok,))
    d.commit()


def set_admin(uid, is_admin):
    d = db()
    if not is_admin and d.execute("select count(*) from users where is_admin=1 and active=1 and id!=?", (uid,)).fetchone()[0] == 0:
        raise ValueError("At least one active admin must remain")
    d.execute("update users set is_admin=? where id=?", (int(is_admin), uid))
    d.commit()


def account_info(uid):
    r = db().execute("select id,email,name,is_admin,created,last_login from users where id=?", (uid,)).fetchone()
    return dict(r) if r else None


def set_name(uid, name):
    name = (name or "").strip()[:80]
    if not name:
        raise ValueError("Enter your name")
    d = db(); d.execute("update users set name=? where id=?", (name, uid)); d.commit()


def change_password(uid, current, new):
    d = db()
    r = d.execute("select pw from users where id=?", (uid,)).fetchone()
    if not r or not check_password_hash(r["pw"], current or ""):
        raise ValueError("Your current password is wrong")
    if len(new or "") < MIN_PASSWORD:
        raise ValueError(f"New password must be at least {MIN_PASSWORD} characters")
    d.execute("update users set pw=?, pw_ver=coalesce(pw_ver,0)+1 where id=?", (generate_password_hash(new), uid)); d.commit()


def check_own_password(uid, password):
    r = db().execute("select pw from users where id=?", (uid,)).fetchone()
    return bool(r) and check_password_hash(r["pw"], password or "")


def is_last_admin(uid):
    d = db()
    me = d.execute("select is_admin from users where id=?", (uid,)).fetchone()
    others = d.execute("select count(*) from users where id!=?", (uid,)).fetchone()[0]
    admins = d.execute("select count(*) from users where is_admin=1 and active=1 and id!=?", (uid,)).fetchone()[0]
    return bool(me and me["is_admin"]) and others > 0 and admins == 0


def record_terms(uid, version):
    """When this person agreed to the Terms of Service and Privacy Policy, and which version."""
    d = db()
    d.execute("update users set terms_accepted=?, terms_version=? where id=?", (time.time(), version, uid))
    d.commit()


def delete_user(uid):
    """Permanently remove an account and everything in its workspace."""
    d = db()
    d.execute("delete from users where id=?", (uid,))
    d.execute("update users set sponsor_id=null, share_ai=0, share_apify=0 where sponsor_id=?", (uid,))
    d.commit()
    h = user_home(uid)
    if h.exists() and h.resolve().is_relative_to((DATA / "users").resolve()):
        shutil.rmtree(h)


KEEP_ACTIVITY_DAYS = 365


def log_event(user_id, email, kind, action, detail="", ip=""):
    """One line of the admin activity log. Never pass key values, passwords or resume contents here."""
    d = db()
    d.execute("insert into activity(ts,user_id,email,kind,action,detail,ip) values(?,?,?,?,?,?,?)",
              (time.time(), user_id, email or "", kind, action, (detail or "")[:300], ip or ""))
    if secrets.randbelow(200) == 0:  # occasional cleanup of very old entries
        d.execute("delete from activity where ts<?", (time.time() - KEEP_ACTIVITY_DAYS * 86400,))
    d.commit()


def list_activity(user_id=None, kind=None, before=None, limit=100):
    q, a = "select id,ts,user_id,email,kind,action,detail,ip from activity where 1=1", []
    if user_id:
        q += " and user_id=?"; a.append(user_id)
    if kind:
        q += " and kind=?"; a.append(kind)
    if before:
        q += " and id<?"; a.append(before)
    q += " order by id desc limit ?"; a.append(min(int(limit), 500))
    return [dict(r) for r in db().execute(q, a)]


# ---------------- password reset ----------------
def _h(tok):
    return hashlib.sha256((tok or "").encode()).hexdigest()


def create_reset(email):
    """Returns (token, user) for an active account, or None. Only the token's hash is stored."""
    d = db()
    u = d.execute("select id,email,name from users where email=? and active=1", ((email or "").strip().lower(),)).fetchone()
    if not u:
        return None
    tok = secrets.token_urlsafe(32)
    d.execute("delete from resets where created<?", (time.time() - 86400,))
    d.execute("insert into resets values(?,?,?,null)", (_h(tok), u["id"], time.time()))
    d.commit()
    return tok, dict(u)


def check_reset(tok):
    r = db().execute("select r.user_id, u.email from resets r join users u on u.id=r.user_id "
                     "where r.hash=? and r.used is null and u.active=1 and r.created>?",
                     (_h(tok), time.time() - RESET_MINUTES * 60)).fetchone()
    return dict(r) if r else None


def reset_password(tok, new):
    r = check_reset(tok)
    if not r:
        raise ValueError("This reset link has expired or was already used. Request a new one.")
    if len(new or "") < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters")
    d = db(); now = time.time()
    d.execute("update users set pw=?, pw_ver=coalesce(pw_ver,0)+1 where id=?", (generate_password_hash(new), r["user_id"]))
    d.execute("update resets set used=? where user_id=? and used is null", (now, r["user_id"]))  # kill every other link too
    d.commit()
    return r["user_id"]


def pw_ver(uid):
    r = db().execute("select pw_ver from users where id=?", (uid,)).fetchone()
    return (r and r["pw_ver"]) or 0


def add_access_request(name, email, link, reason, ip, resume=""):
    d = db()
    d.execute("insert into access_requests(ts,name,email,link,reason,ip,resume) values(?,?,?,?,?,?,?)",
              (time.time(), name, email, link, reason, ip, resume))
    d.commit()


def list_access_requests():
    return [dict(r) for r in db().execute("select * from access_requests order by ts desc limit 500")]


def admin_emails():
    return [r[0] for r in db().execute("select email from users where is_admin=1 and active=1")]
