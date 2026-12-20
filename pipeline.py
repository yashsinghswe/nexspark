"""Job agent CLI.  python pipeline.py run | status | mark <id> <status> | check-llm | report
Never submits applications: you review and click submit yourself."""
import argparse, json, os, re, sys, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv

import report as report_mod
import resume_builder as rb
import sources
from router import AllBusy, Router
from store import connect, home, load_apify, save_apify

MULTI = bool(os.environ.get("JOBAGENT_HOME"))  # set by the web server: one workspace per user
if not MULTI:
    load_dotenv()  # single-user CLI only; never load the owner's .env into another user's run
ROOT = home()
CFG = yaml.safe_load((ROOT / "config.yaml").read_text())
import facts as facts_mod
# the resume plus the skills the user confirmed when nexSpark asked them ("Have you used Docker?")
MASTER = facts_mod.merge(json.loads((ROOT / "master_resume.json").read_text()), facts_mod.load(ROOT))
PROFILE = CFG["profile"]
TRACKS = list(MASTER.get("summaries") or {}) or ["main"]


# Scoring and resume writing run in worker threads: LOCK guards the database writes and the progress file.
LOCK = threading.RLock()


class Progress(dict):
    """Plain-language run progress. Written to progress.json so the web server can show it."""
    def _save(self):
        tmp = ROOT / "progress.json.tmp"
        tmp.write_text(json.dumps(self))
        tmp.replace(ROOT / "progress.json")

    def update(self, *a, **k):
        with LOCK:
            super().update(*a, **k); self._save()

    def add(self, **k):
        """Add to counters: PROGRESS.add(scored=1)."""
        with LOCK:
            for x, v in k.items():
                self[x] = self.get(x, 0) + v
            self._save()

    def clear(self):
        with LOCK:
            super().clear(); self._save()


PROGRESS = Progress()


# ---------------- company logos ----------------
LOGO_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}


def save_logo(url, company):
    """Download a company's logo once into ROOT/logos and return its file name (or None).
    One file per company, so later jobs from the same company reuse it."""
    import hashlib
    import requests
    if not url or not str(url).startswith("https://") or not company:
        return None
    d = ROOT / "logos"
    d.mkdir(exist_ok=True)
    stem = hashlib.sha1(company.strip().lower().encode()).hexdigest()[:16]
    for ext in LOGO_TYPES.values():
        if (d / f"{stem}.{ext}").exists():
            return f"{stem}.{ext}"
    try:
        r = requests.get(url, timeout=8, stream=True)
        ext = LOGO_TYPES.get(r.headers.get("content-type", "").split(";")[0].strip())
        if r.status_code != 200 or not ext:
            return None
        data = r.raw.read(300_000 + 1, decode_content=True)
        if len(data) > 300_000 or len(data) < 100:
            return None
        (d / f"{stem}.{ext}").write_bytes(data)
        return f"{stem}.{ext}"
    except Exception:
        return None


# ---------------- filters (no LLM calls) ----------------
def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def years_required(text):
    t = text.lower()
    pat = r"(\d{1,2})\s*\+?\s*(?:(?:-|to)\s*\d{1,2}\s*)?(?:years|yrs)"
    nums = [int(m.group(1)) for m in re.finditer(pat, t)
            if "experience" in t[m.end():m.end() + 45] or "experience" in t[max(0, m.start() - 45):m.start()]]
    nums = [n for n in nums if n < 20]  # "over 25 years of experience" is about the company, not the role
    return max(nums) if nums else None  # "2+ years of Python, 5+ years of experience" needs 5


def age_days(posted):
    if not posted:
        return None
    try:
        d = datetime.fromisoformat(posted.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - d).days
    except Exception:
        return None


def has_word(k, text):
    """True if k appears in text as whole words ("ai" matches "AI Engineer", not "maintain")."""
    k = k.lower().strip()
    return bool(k) and re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", text) is not None


def prefilter(j, recheck=False):
    f, t = CFG.get("filters") or {}, j["title"].lower()
    if any(has_word(k, t) for k in f.get("title_exclude") or []):
        return "title-excluded"
    inc = f.get("title_include") or []
    if inc and not any(has_word(k, t) for k in inc):
        return "title"
    loc = (j["location"] + " " + j["description"][:300]).lower()
    ok_locs = [k.lower() for k in PROFILE.get("locations_ok") or []]
    if j["location"] and ok_locs and not any(k in loc for k in ok_locs):
        return "location"
    y = years_required(j["description"])
    if y is not None and PROFILE.get("max_years_required") is not None and y > PROFILE["max_years_required"]:
        return f"needs {y}+ yrs"
    mn = PROFILE.get("min_years_required")
    if y is not None and mn and y < mn:
        return f"below {mn} yrs"
    a = age_days(j["posted"])
    if not recheck and a is not None and f.get("max_age_days") and a > f["max_age_days"]:
        return "stale"
    d = j["description"].lower()
    if any(x.lower() in d for x in PROFILE.get("dealbreakers") or []):
        return "dealbreaker"
    return None


# ---------------- LLM steps ----------------
SCORE_SYS = ("You are a strict, honest job-fit evaluator for ONE candidate. Reply with a JSON array only. "
             "For each job return {\"i\":int,\"score\":0-100,\"track\":" + "|".join(f'"{t}"' for t in TRACKS) + ","
             "\"min_years\":int|null,\"verdict\":\"one sentence\",\"must_have\":[..],\"gaps\":[..],\"red_flags\":[..]}. "
             "Score on real overlap with the candidate's evidence, not buzzwords. Penalise heavily if the role needs "
             "more experience than the candidate has, or is outside the candidate's field.\n\nCANDIDATE:\n"
             + (PROFILE.get("summary") or "") + "\n\nRESUME BANK:\n" + json.dumps(MASTER["experience"])[:6000]
             + "\nSKILLS: " + json.dumps(MASTER["skills"]))


def score_batch(router, jobs):
    body = "\n\n".join(f"[{i}] {j['title']} | {j['company']} | {j['location']}\n{j['description'][:2200]}"
                       for i, j in enumerate(jobs))
    res = router.json("fast", SCORE_SYS, body, max_tokens=6000)
    return {r["i"]: r for r in res if isinstance(r, dict) and "i" in r}


TAILOR_SYS = ("You tailor ONE candidate's resume to ONE job. The candidate can be in any field (healthcare, finance, "
              "sales, teaching, engineering, operations, design, law, trades...). Use ONLY the master resume bank: never "
              "invent skills, tools, employers, certifications, numbers or outcomes.\n"
              "Step 1 - keywords: list the job description's important keywords (skills, tools, methods, certifications, "
              "domain terms, exactly as the job writes them). For each, decide if the master genuinely shows it. If yes, "
              "give `evidence`: a short phrase copied WORD FOR WORD from the master that proves it. If the master does "
              "not show it, put it in `missing` instead. Never stretch: a related but different skill is missing.\n"
              "Step 1b - inferred skills: from `missing`, pick AT MOST 4 tools or techniques that someone who did one "
              "specific bullet's work would almost certainly have used day to day (e.g. a Python data pipeline that "
              "transforms query results -> Pandas; an ML training bullet -> NumPy). For each give {\"keyword\": the "
              "job's term, \"bullet_id\": that bullet's id, \"reason\": one short sentence on why that work implies "
              "it}. Never infer certifications, degrees, years of experience, seniority, employers, spoken languages, "
              "cloud platforms or major frameworks the resume never mentions, or anything with a number. If nothing "
              "is a near-certain implication, return an empty list.\n"
              "Step 2 - put the job's keywords into the resume. The goal is coverage of this job's REQUIREMENTS "
              "(skills, tools, methods, domain terms it asks for), not nicer grammar. In each selected bullet, look for "
              "words that mean the same thing as a supported keyword and REPLACE those words with the job's exact "
              "keyword (e.g. bullet says 'human approval', job asks for 'human-in-the-loop controls' -> replace). "
              "For every replacement add {\"keyword\": the job's term, \"replaces\": the exact words from the "
              "original bullet it replaces} to that bullet's `added`. Do NOT bolt on tools or skills the bullet does "
              "not already describe (no 'using Python', no 'integrating Git and Docker') - those belong in the skills "
              "list, not in a bullet. Never change wording only for style. If nothing in a bullet can be replaced by a "
              "supported keyword, return it unchanged. Aim to place 1-2 supported keywords in most selected bullets: "
              "wherever a bullet already describes the thing a keyword names (e.g. 'agent platform' -> 'agentic AI "
              "platform'), use the job's term. Everything else in the bullet stays word for word: keep every number, "
              "name, tool and outcome. You may "
              "also add each inferred skill into ITS OWN bullet with a few words (e.g. '... using Pandas'), listed "
              "in `added` as {\"keyword\": ..., \"inferred\": true}.\n"
              "Also: rewrite the summary (2-3 sentences) so it names the job's top required keywords that are "
              "supported, and set the headline to the candidate's own role plus 2-4 of those keywords. Never mention "
              "education, degrees, graduation status or certifications in the summary or headline: education is "
              "printed separately, exactly as the master has it.\n"
              "Skills under 'Confirmed Skills' were confirmed by the candidate when asked; `confirmed_notes` says "
              "where they used each one and how. You may work a confirmed skill into a bullet of that role or project, "
              "using only what the note says. Never put a 'Familiar With' skill in a bullet, the summary or the headline.\n"
              "Keywords are skills, tools, methods and domain terms only: never list degrees, education, years of "
              "experience or certifications as keywords.\n"
              "Hard limits: never add a number, tool, skill, certification or claim the master does not show; only "
              "insert keywords from your supported list. Select at most 4 bullets per project, most relevant first; "
              "order projects by relevance; include only the projects that best fit this job (usually 3-4, so the resume fits one page) and leave the rest out; skills must be copied exactly from the bank.\n"
              "Reply with JSON only: {\"track_used\":\"" + "|".join(TRACKS).replace("%", "%%") + "\","
              "\"keywords\":[{\"keyword\":str,\"evidence\":str}],\"missing\":[str],\"inferred\":[{\"keyword\":str,\"bullet_id\":str,\"reason\":str}],"
              "\"headline\":str,\"summary\":str,\"skills\":{category:[skill,..]},"
              "\"projects\":[{\"name\":str,\"bullets\":[{\"id\":str,\"text\":str,\"added\":[{\"keyword\":str,\"replaces\":str}]}]}]"
              "%s}")


def tailor(router, j, meta, tier):
    extra = ""  # cover note and recruiter message are written later, only if the Messages tab is opened
    track = meta.get("track", TRACKS[0])
    user = (f"MASTER:\n{json.dumps(MASTER)}\n\nBase summaries ({' / '.join(TRACKS)}) are in the master. "
            f"Preferred track: {track}.\n\nJOB: {j['title']} at {j['company']}\n{j['description'][:6000]}\n"
            f"Must-have: {meta.get('must_have')}\nGaps to avoid papering over: {meta.get('gaps')}")
    # thinking models spend part of max_tokens before replying; a low limit cuts the resume off mid-reply
    return router.json("quality", TAILOR_SYS % extra, user, max_tokens=16000)


# ---------------- commands ----------------
def apply_search_settings(db, n=0):
    """Merge the search settings saved from the web page (Apify input, token, job count) into CFG."""
    srcs = CFG.setdefault("sources", {})
    base = (srcs.get("apify") or [{"name": "linkedin-public", "actor_id": "cheap_scraper/linkedin-job-scraper",
                                   "input": {}}])[0]
    s = load_apify(db, {"actor_id": base["actor_id"], **base.get("input", {})})
    if n:
        s["maxJobs"] = n
        save_apify(db, s)
        CFG["max_new_jobs_per_run"] = n
    if s.get("tokens"):  # every saved Apify key: searches spread across them and skip any that run out
        os.environ["APIFY_TOKEN"], os.environ["APIFY_TOKENS"] = s["tokens"][0], ",".join(s["tokens"])
    if s.get("searchQueries"):
        base = {**base, "actor_id": s.get("actor_id") or base["actor_id"],
                "input": {k: v for k, v in s.items() if k not in ("token", "tokens", "actor_id")}}
        srcs["apify"] = [base]
    else:
        srcs["apify"] = []
        print("  no job titles to search set; skipping LinkedIn")
    if srcs["apify"] and not os.environ.get("APIFY_TOKEN"):
        raise SystemExit("No Apify token saved. Add it in Settings → Job search.")


def shared_db():
    """Keys an admin shared with this user: the server passes the admin's database path."""
    p = os.environ.get("JOBAGENT_SHARED_DB")
    return connect(p) if p and os.path.exists(p) else None


def cmd_run(a):
    db = connect()
    router = Router(CFG, db, env={} if MULTI else None, shared_db=shared_db())
    PROGRESS.clear(); PROGRESS.update(stage="discover", t0=time.time())
    if getattr(a, "tailor_only", False):  # finish writing resumes for jobs already scored; no new search
        out_dir = ROOT / "output" / str(date.today())
        out_dir.mkdir(parents=True, exist_ok=True)
        w = Writer(db, router, out_dir)
        w.queue_waiting()
        w.join()
        return finish(db, router, out_dir)
    apply_search_settings(db, getattr(a, "max", 0) or 0)
    if not a.dry and not MASTER.get("experience"):
        raise SystemExit("Your resume is empty. Upload it on the Resume page first.")
    print("Discovering jobs...")
    sources.ON_PROGRESS = lambda done, total: PROGRESS.update(searched=done, search_total=total)
    found = sources.fetch_all(CFG)
    own_tok = load_apify(db).get("token")
    db.execute("insert into run_log values(?,?,?,?)",
               (time.time(), int(bool(a.dry)), sum(1 for j in found if not j["source"].startswith(("greenhouse:", "lever:"))),
                int(MULTI and not own_tok and bool(os.environ.get("APIFY_TOKEN")))))
    db.commit()
    seen_keys = {norm(r[0] + r[1]) for r in db.execute("select company,title from jobs")}
    new, skipped, dupes = [], {}, 0
    for j in found:
        k = norm(j["company"] + j["title"])
        if not j["url"] or k in seen_keys or db.execute("select 1 from jobs where id=?", (j["id"],)).fetchone():
            dupes += 1
            continue
        seen_keys.add(k)
        why = prefilter(j)
        if why:
            skipped[why] = skipped.get(why, 0) + 1
            db.execute("insert or ignore into jobs(id,url,title,company,location,source,posted,description,status,logo,links) "
                       "values(?,?,?,?,?,?,?,?,?,?,?)",
                       (j["id"], j["url"], j["title"], j["company"], j["location"], j["source"], j["posted"],
                        j["description"], "filtered:" + why, save_logo(j.get("logo"), j["company"]),
                        json.dumps(j.get("links") or {})))
        else:
            new.append(j)
    db.commit()
    # jobs an earlier run filtered out get another look, so changing the filters also brings back recent ones
    cols = ["id", "url", "title", "company", "location", "source", "posted", "description", "logo_file", "links"]
    for r in db.execute("select id,url,title,company,location,source,posted,description,logo,links from jobs "
                        "where status like 'filtered:%' and not coalesce(archived,0)").fetchall():
        j = dict(zip(cols, r))
        j["links"] = json.loads(j["links"] or "{}")
        age = age_days(j["posted"])
        if (age is None or age <= 7) and j["url"] and not prefilter(j, recheck=True):
            new.append(j)
            print(f"  earlier filtered, now passes: {j['company']} - {j['title']}")
    new = new[: CFG.get("max_new_jobs_per_run", 200)]
    print(f"{len(found)} found, {dupes} already seen, {len(new)} pass filters. Filtered out: {skipped}")
    why_plain = {}
    for w, c in skipped.items():
        lab = ("asked for more experience" if w.startswith("needs") else
               "title had a word you excluded" if w == "title-excluded" else
               "title didn't match what you're looking for" if w == "title" else
               "had one of your dealbreakers" if w == "dealbreaker" else w)
        why_plain[lab] = why_plain.get(lab, 0) + c
    PROGRESS.update(stage="filtered", found=len(found), passed=len(new), filtered=sum(skipped.values()),
                    seen=dupes, reasons=sorted(why_plain.items(), key=lambda x: -x[1]),
                    scored=0, good=0, dry=bool(a.dry))
    if a.dry:
        for j in new:
            print(" -", j["company"], "|", j["title"], "|", j["location"])
        return

    out_dir = ROOT / "output" / str(date.today())
    out_dir.mkdir(parents=True, exist_ok=True)
    w = Writer(db, router, out_dir)
    w.queue_waiting()  # jobs left from earlier searches first
    PROGRESS.update(stage="score")

    def score_one_batch(batch):
        if w.stop:
            return
        try:
            scores = score_batch(router, batch)
        except AllBusy as e:
            w.stop = str(e)
            return
        except Exception as e:  # a bad reply loses this batch only; the jobs come back in a later search
            print(f"  scoring failed for {len(batch)} jobs: {e}")
            return
        for idx, j in enumerate(batch):
            s = scores.get(idx, {"score": 0, "verdict": "unscored"})
            sc = int(s.get("score", 0))
            tier = "A" if sc >= CFG["tiers"]["A"] else "B" if sc >= CFG["tiers"]["B"] else "C"
            logo = j.get("logo_file") or save_logo(j.get("logo"), j["company"])
            with LOCK:
                db.execute("insert or replace into jobs(id,url,title,company,location,source,posted,description,"
                           "status,score,tier,track,parsed,logo,links) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (j["id"], j["url"], j["title"], j["company"], j["location"], j["source"], j["posted"],
                            j["description"], "scored" if tier != "C" else "low-fit", sc, tier,
                            s.get("track", TRACKS[0]), json.dumps(s), logo, json.dumps(j.get("links") or {})))
                db.commit()
                print(f"  {sc:>3} {tier} {j['company']} - {j['title']}")
                PROGRESS.add(scored=1, good=int(tier != "C"))
                PROGRESS.update(last=f"{j['company']} - {j['title']}")
                if sc > (PROGRESS.get("top") or {}).get("score", -1):
                    PROGRESS.update(top={"score": sc, "title": j["title"], "company": j["company"]})
            if tier != "C":
                w.queue(j["id"])  # start its resume now instead of after all scoring

    bs = CFG["batch_size"]
    with ThreadPoolExecutor(max_workers=(CFG.get("parallel") or {}).get("score", 4)) as pool:
        list(pool.map(score_one_batch, [new[i:i + bs] for i in range(0, len(new), bs)]))
    PROGRESS.update(stage="tailor")
    w.join()
    finish(db, router, out_dir)


class Writer:
    """Writes tailored resumes in parallel, as jobs qualify. The router keeps the calls within each key's
    per-minute and daily limits; when the AI is used up, the rest stay queued for the next search."""

    def __init__(self, db, router, out_dir):
        self.db, self.router, self.out_dir, self.stop, self.futs = db, router, out_dir, None, []
        self.pool = ThreadPoolExecutor(max_workers=(CFG.get("parallel") or {}).get("tailor", 8))
        PROGRESS.update(tailor_total=0, tailored=0)

    def queue_waiting(self):
        with LOCK:
            ids = [r[0] for r in self.db.execute("select id from jobs where status='scored' and "
                                                 "not coalesce(archived,0) order by score desc")]
        for jid in ids:
            self.queue(jid)

    def queue(self, jid):
        if not self.stop:
            PROGRESS.add(tailor_total=1)
            self.futs.append(self.pool.submit(self._one, jid))

    def _one(self, jid):
        if self.stop:
            return
        try:
            tailor_one(self.db, self.router, jid, self.out_dir)
        except AllBusy as e:
            self.stop = str(e)
        except Exception as e:  # never let one job stop the others
            traceback.print_exc()
            print(f"  resume writing failed for job {jid}: {e}; will retry on the next search")

    def join(self):
        while True:  # scoring may still be adding jobs while the first ones finish
            pending = [f for f in self.futs if not f.done()]
            if not pending:
                break
            for f in pending:
                f.result()
        self.pool.shutdown(wait=True)
        if self.stop:
            print(f"\nStopped early: {self.stop}")
            PROGRESS.update(stopped=self.stop)


def tailor_pending(db, router, out_dir):
    """Write resumes for every queued job (used by `report`-style callers)."""
    w = Writer(db, router, out_dir)
    w.queue_waiting()
    w.join()


def tailor_one(db, router, jid, out_dir):
    with LOCK:
        r = db.execute("select id,url,title,company,location,source,posted,description,score,tier,track,parsed "
                       "from jobs where id=? and status='scored'", (jid,)).fetchone()
    if not r:
        return
    j = dict(zip(["id", "url", "title", "company", "location", "source", "posted", "description"], r[:8]))
    meta = json.loads(r[11])
    try:
        t = tailor(router, j, meta, r[9])
    except AllBusy:
        raise
    except Exception as e:  # bad reply: leave the job queued so the next search tries again
        print(f"  tailoring failed for {j['company']} - {j['title']}: {e}; will retry on the next search")
        PROGRESS.add(tailor_failed=1)
        return
    clean, warns = rb.validate(MASTER, t, j["description"], f"{j['title']} {j['company']}")
    fn = f"{r[8]}-{norm(j['company']).replace(' ', '-')[:25]}-{norm(j['title']).replace(' ', '-')[:30]}.docx"
    rb.build_docx(MASTER, {**clean, "headline": clean.get("headline") or (MASTER.get("headlines") or {}).get(t.get("track_used", TRACKS[0]), "")},
                  out_dir / fn)
    meta.update({"projects": clean["projects"], "warnings": warns, "summary": clean["summary"],
                 "headline": clean.get("headline") or "",
                 "keywords_matched": clean["keywords_matched"], "keywords_missing": clean["keywords_missing"],
                 "inferred": clean.get("inferred", []), "key_skills": clean["skills"].get("Key Skills", []),
                 "cover_note": t.get("cover_note"), "outreach": t.get("outreach")})
    with LOCK:
        db.execute("update jobs set status='ready', materials=?, parsed=? where id=?",
                   (str(out_dir / fn), json.dumps(meta), jid))
        db.commit()
        PROGRESS.add(tailored=1)
        PROGRESS.update(last=f"{j['company']} - {j['title']}")
        print(f"  tailored: {j['company']} - {j['title']}" + (f"  ({len(warns)} warnings)" if warns else ""))


def finish(db, router, out_dir):
    rows = []
    for r in db.execute("select id,url,title,company,location,source,score,tier,track,materials,parsed from jobs "
                        "where status='ready' and not coalesce(archived,0) order by score desc"):
        rows.append({"id": r[0], "url": r[1], "title": r[2], "company": r[3], "location": r[4], "source": r[5],
                     "score": r[6], "tier": r[7], "track": r[8],
                     "file": Path(r[9]).name,
                     "meta": json.loads(r[10])})
    PROGRESS.update(stage="report")
    p = report_mod.write(rows, out_dir, ROOT / "answers.yaml")
    PROGRESS.update(ready=len(rows))
    print(f"\nReview page: {p}\nLLM usage today:\n  " + "\n  ".join(router.usage_report() or ["(none)"]))


def cmd_retailor(a):
    db = connect()
    router = Router(CFG, db, env={} if MULTI else None, shared_db=shared_db())
    row = db.execute("select materials from jobs where id=?", (a.id,)).fetchone()
    out_dir = Path(row[0]).parent if row and row[0] else ROOT / "output" / str(date.today())
    out_dir = ROOT / Path(*out_dir.parts[out_dir.parts.index("output"):]) if "output" in out_dir.parts else out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    db.execute("update jobs set status='scored' where id=?", (a.id,))
    db.commit()
    try:
        tailor_one(db, router, a.id, out_dir)
    finally:  # whatever happened, the job goes back to Ready if it had a resume before
        if db.execute("select status from jobs where id=?", (a.id,)).fetchone()[0] == "scored" and row and row[0]:
            db.execute("update jobs set status='ready' where id=?", (a.id,))
            db.commit()


def cmd_addjob(a):
    """A job the user added by hand: score it, then always write its resume (the user picked this job)."""
    db = connect()
    router = Router(CFG, db, env={} if MULTI else None, shared_db=shared_db())
    r = db.execute("select id,url,title,company,location,source,posted,description from jobs where id=? and status='adding'",
                   (a.id,)).fetchone()
    if not r:
        return
    j = dict(zip(["id", "url", "title", "company", "location", "source", "posted", "description"], r))
    try:
        s = score_batch(router, [j]).get(0) or {}
        sc = int(s.get("score", 0))
    except Exception as e:  # no score: nothing to show, so the job is removed and the page reports the error
        print(f"  scoring failed: {e}")
        db.execute("delete from jobs where id=?", (a.id,))
        db.commit()
        sys.exit(1)
    tier = "A" if sc >= CFG["tiers"]["A"] else "B" if sc >= CFG["tiers"]["B"] else "C"
    db.execute("update jobs set status='scored', score=?, tier=?, track=?, parsed=? where id=?",
               (sc, tier, s.get("track", TRACKS[0]), json.dumps(s), a.id))
    db.commit()
    out_dir = ROOT / "output" / str(date.today())
    out_dir.mkdir(parents=True, exist_ok=True)
    tailor_one(db, router, a.id, out_dir)  # if this fails the job stays "Awaiting resume" and the next search retries


def cmd_report(a):
    db = connect()
    out_dir = ROOT / "output" / str(date.today())
    out_dir.mkdir(parents=True, exist_ok=True)
    finish(db, Router(CFG, db, env={} if MULTI else None), out_dir)


def cmd_status(a):
    db = connect()
    for s, n in db.execute("select status,count(*) from jobs group by status order by 2 desc"):
        print(f"{n:>4}  {s}")


def cmd_mark(a):
    db = connect()
    db.execute("update jobs set status=?, applied_on=? where id=?",
               (a.status, str(date.today()) if a.status == "applied" else None, a.id))
    db.commit()
    print("updated")


def cmd_check(a):
    db = connect()
    r = Router(CFG, db, env={} if MULTI else None)
    if not r.providers:
        print("No keys found. Fill .env first.")
    for name, p in r.providers.items():
        for key in p["keys"]:
            try:
                c = r._client(name, p, key)
                x = c.chat.completions.create(model=p["models"]["default"], max_tokens=5,
                                              messages=[{"role": "user", "content": "say ok"}])
                print(f"OK    {name} …{key[-4:]} model={p['models']['default']}")
            except Exception as e:
                print(f"FAIL  {name} …{key[-4:]} model={p['models']['default']}: {str(e)[:140]}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("run"); r.add_argument("--dry", action="store_true", help="discover + filter only, no LLM calls")
    r.add_argument("--max", type=int, default=0, help="jobs to fetch (and consider) this run")
    r.add_argument("--tailor-only", action="store_true", help="only write resumes for jobs already scored"); r.set_defaults(f=cmd_run)
    rt = sp.add_parser("retailor", help="write one job's resume again (e.g. after the user confirmed new skills)")
    rt.add_argument("id"); rt.set_defaults(f=cmd_retailor)
    aj = sp.add_parser("addjob", help="score and write a resume for a job the user added by hand")
    aj.add_argument("id"); aj.set_defaults(f=cmd_addjob)
    sp.add_parser("status").set_defaults(f=cmd_status)
    sp.add_parser("report").set_defaults(f=cmd_report)
    sp.add_parser("check-llm").set_defaults(f=cmd_check)
    m = sp.add_parser("mark"); m.add_argument("id"); m.add_argument("status", choices=["applied", "interview", "rejected", "skip"]); m.set_defaults(f=cmd_mark)
    args = ap.parse_args()
    if args.cmd != "run":
        args.f(args)
        sys.exit()
    # a run records its own state in run.json so the web server can show it
    st = ROOT / "run.json"
    st.write_text(json.dumps({"running": True, "pid": os.getpid(), "started": time.time(), "error": None}))
    err = None
    try:
        args.f(args)
    except SystemExit as e:
        err = str(e.code) if e.code not in (None, 0) else None
    except Exception as e:
        traceback.print_exc()
        err = f"{type(e).__name__}: {e}"[:300]
    st.write_text(json.dumps({"running": False, "pid": os.getpid(), "finished": time.time(), "error": err}))
    sys.exit(1 if err else 0)
