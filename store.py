import json
import os
import sqlite3
from pathlib import Path

SCHEMA = """
create table if not exists jobs(
  id text primary key, url text, title text, company text, location text, source text,
  posted text, description text, status text default 'new', score integer, tier text,
  track text, parsed text, materials text, created text default (date('now')), applied_on text);
create table if not exists cache(k text primary key, v text);
create table if not exists usage(kid text primary key, day text, calls integer, cooldown_until real, strikes integer, note text default '');
create table if not exists keys(id integer primary key autoincrement, provider text, key text, label text);
create table if not exists settings(k text primary key, v text);
create table if not exists usage_log(day text, provider text, shared integer, calls integer, primary key(day, provider, shared));
create table if not exists run_log(started real, dry integer, apify_jobs integer, shared_apify integer);
"""

CODE = Path(__file__).parent
DATA = Path(os.environ.get("JOBAGENT_DATA") or CODE / "data")


def home():
    """The workspace holding one user's data. Multi-user mode sets JOBAGENT_HOME per user."""
    return Path(os.environ.get("JOBAGENT_HOME") or CODE)


def connect(path=None):
    p = Path(path) if path else home() / "state.db"
    if not p.is_absolute():
        p = CODE / p
    db = sqlite3.connect(p, timeout=30, check_same_thread=False)  # searches share it across worker threads
    db.executescript(SCHEMA)
    if "logo" not in [r[1] for r in db.execute("pragma table_info(jobs)")]:
        db.execute("alter table jobs add column logo text")  # saved company logo file name
        db.commit()
    if "links" not in [r[1] for r in db.execute("pragma table_info(jobs)")]:
        db.execute("alter table jobs add column links text")  # JSON: company page, poster, applicants and other listing details
        db.commit()
    if "archived" not in [r[1] for r in db.execute("pragma table_info(jobs)")]:
        db.execute("alter table jobs add column archived integer default 0")  # hidden from the job lists, status kept
        db.commit()
    return db


# ---------------- secrets at rest ----------------
# AI keys and Apify tokens are stored encrypted. The encryption key comes from ENCRYPTION_KEY
# (recommended on a server, kept apart from the data disk) or from DATA/encryption_key (created once).
_F = None


def _fernet():
    global _F
    if _F is None:
        from cryptography.fernet import Fernet
        k = os.environ.get("ENCRYPTION_KEY")
        if not k:
            f = DATA / "encryption_key"
            if not f.exists():
                DATA.mkdir(parents=True, exist_ok=True)
                f.write_text(Fernet.generate_key().decode())
                os.chmod(f, 0o600)
            k = f.read_text().strip()
        _F = Fernet(k.encode())
    return _F


def seal(s):
    if not s or str(s).startswith("enc:"):
        return s
    return "enc:" + _fernet().encrypt(str(s).encode()).decode()


def unseal(s):
    if not s or not str(s).startswith("enc:"):
        return s  # older plain values still work; they are re-saved encrypted by encrypt_existing()
    return _fernet().decrypt(s[4:].encode()).decode()


def get_keys(db, provider=None):
    """[(id, provider, plain key)] for this workspace."""
    q, a = ("select id,provider,key from keys where provider=?", (provider,)) if provider else ("select id,provider,key from keys", ())
    return [(i, p, unseal(k)) for i, p, k in db.execute(q, a)]


def add_key(db, provider, key, label=""):
    if any(k == key for _, _, k in get_keys(db, provider)):
        return False
    db.execute("insert into keys(provider,key,label) values(?,?,?)", (provider, seal(key), label))
    return True


def load_apify(db, default=None):
    """Search settings plus the Apify keys: "tokens" is every saved key, "token" the first one.
    Keys live in the keys table (provider "apify"), like the AI keys; a key saved the old way moves there."""
    r = db.execute("select v from settings where k='apify'").fetchone()
    s = json.loads(r[0]) if r else dict(default or {})
    if r and s.get("token"):
        add_key(db, "apify", unseal(s["token"]), "moved from settings")
        db.execute("insert or replace into settings values('apify',?)", (json.dumps({**s, "token": ""}),))
        db.commit()
    tokens = [k for _, _, k in get_keys(db, "apify")]
    s["tokens"], s["token"] = tokens, tokens[0] if tokens else ""
    return s


def save_apify(db, s):
    """Saves the search settings. Keys are added and removed through the keys table, never here."""
    s = {k: v for k, v in s.items() if k not in ("token", "tokens")}
    db.execute("insert or replace into settings values('apify',?)", (json.dumps({**s, "token": ""}),))
    db.commit()


def encrypt_existing(db):
    """Encrypt any keys or tokens saved before encryption existed."""
    for i, k in db.execute("select id,key from keys").fetchall():
        if k and not k.startswith("enc:"):
            db.execute("update keys set key=? where id=?", (seal(k), i))
    r = db.execute("select v from settings where k='apify'").fetchone()
    if r:
        s = json.loads(r[0])
        if s.get("token") and not s["token"].startswith("enc:"):
            s["token"] = seal(s["token"])
            db.execute("insert or replace into settings values('apify',?)", (json.dumps(s),))
    db.commit()
