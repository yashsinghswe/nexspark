"""Job discovery. Apify actors (paid credit) + Greenhouse/Lever public boards (free)."""
import hashlib, html, os, re
from datetime import datetime, timezone
import time

import requests


def strip_html(s):
    """Plain text that keeps the listing's line breaks, paragraphs and bullet points."""
    s = re.sub(r"(?i)<\s*(br|/p|/div|/h\d|/ul|/ol|/tr)\b[^>]*>", "\n", s or "")
    s = re.sub(r"(?i)<\s*li\b[^>]*>", "\n• ", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"[ \t\r\f\v\u00a0]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def _pick(item, keys):
    for k in keys:
        if item.get(k):
            return item[k]
    return ""


def listing_extras(it):
    """Useful listing details beyond the basics: links and facts shown on the job page."""
    clean = lambda u: str(u or "").split("?")[0].strip()
    sal = it.get("salaryInfo")
    x = {"company_url": clean(it.get("companyUrl")), "apply_url": str(it.get("applyUrl") or "").strip(),
         "poster": str(it.get("posterFullName") or "").strip(), "poster_url": clean(it.get("posterProfileUrl")),
         "applicants": str(it.get("applicationsCount") or "").strip(), "employment": str(it.get("contractType") or "").strip(),
         "seniority": str(it.get("experienceLevel") or "").strip(), "industry": str(it.get("sector") or "").strip(),
         "salary": " – ".join(map(str, sal)) if isinstance(sal, list) else str(sal or "").strip()}
    if x["seniority"] == "Not Applicable":
        x["seniority"] = ""
    return {k: v for k, v in x.items() if v}


def make(source, title, company, location, url, posted, desc, logo="", extra=None):
    jid = hashlib.sha1((url or f"{company}{title}").encode()).hexdigest()[:12]
    return {"id": jid, "source": source, "title": str(title).strip(), "company": str(company).strip(),
            "location": str(location).strip(), "url": str(url).strip(), "posted": str(posted or ""),
            "description": strip_html(str(desc))[:7000], "logo": str(logo or ""), "links": extra or {}}


CHEAP_DATES = {"24h": "r86400", "day": "r86400", "week": "r604800", "month": "r2592000"}
CHEAP_WORK = {"remote": ["remote"], "hybrid": ["hybrid"], "onsite": ["on-site"], "on-site": ["on-site"]}


# Called as ON_PROGRESS(done, total) when a title's search finishes, so the page can show real progress.
ON_PROGRESS = None


def _progress(done, total):
    if ON_PROGRESS:
        try:
            ON_PROGRESS(done, total)
        except Exception:
            pass


# Shared search results: LinkedIn's results for one title + locations + filters are saved for a few hours and
# reused by every account that runs the same search. Identical searches then get identical jobs, and the repeat
# costs no Apify credit. Only public listings are kept here; nothing about any user.
CACHE_HOURS = 6


def _cache_file(actor_id, base, title):
    import hashlib, json
    from store import DATA
    key = json.dumps({"actor": actor_id, "keyword": title.strip().lower(),
                      "locations": sorted(x.strip().lower() for x in base.get("locations") or []),
                      "publishedAt": base.get("publishedAt"), "workType": base.get("workType")}, sort_keys=True)
    d = DATA / "search_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".json")


def _cached(actor_id, base, title):
    """Saved results for this exact search if fresh and big enough for this run's share, else None."""
    import json
    f = _cache_file(actor_id, base, title)
    try:
        c = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    if time.time() - c["ts"] > CACHE_HOURS * 3600:
        return None
    # usable if it asked for at least as many jobs, or LinkedIn had fewer than it asked for
    if c["max"] < base["maxItems"] and len(c["items"]) >= c["max"]:
        return None
    if c["ts"] <= _last_search():  # this account searched since these were saved: it has them, fetch fresh ones
        return None
    print(f"  '{title}': using results saved {int((time.time() - c['ts']) / 60)} min ago")
    return c["items"][:base["maxItems"]]


def _last_search():
    """When this account's previous search started (0 if never)."""
    import os, sqlite3
    h = os.environ.get("JOBAGENT_HOME")
    try:
        r = sqlite3.connect(os.path.join(h, "state.db")).execute(
            "select max(started) from run_log where dry=0 and started<?", (time.time() - 60,)).fetchone()
        return r[0] or 0
    except Exception:
        return 0


def _save_cache(actor_id, base, title, items):
    import json
    f = _cache_file(actor_id, base, title)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"ts": time.time(), "max": base["maxItems"], "items": items}))
    tmp.replace(f)


def cheap_scraper_runs(clients, actor_id, inp):
    """cheap_scraper shares one result cap across all titles, so one title can take most of it.
    Start one small run per title, each with an equal share, in parallel. Keep whatever a run
    managed to collect even if it times out. Returns the found jobs (raw items)."""
    from datetime import timedelta
    titles = [t for t in (inp.get("searchQueries") or []) if str(t).strip()]
    if not titles:
        return []
    total = int(inp.get("maxJobs") or 200)
    share = max(1, -(-total // len(titles)))
    base = {"locations": inp.get("locations") or ["India"],
            "publishedAt": CHEAP_DATES.get(inp.get("postedWithin"), "r604800"),
            "maxItems": share, "saveOnlyUniqueItems": True, "enrichCompanyData": False}
    wt = CHEAP_WORK.get(str(inp.get("workType") or "any").lower())
    if wt:
        base["workType"] = wt  # LinkedIn treats this as a hint for logged-out searches
    # Apify's free plan runs at most 5 actors at once per account: keep 5 going on each key, and start the next
    # title as soon as one finishes. A key that is out of credit is set aside and the other keys carry on.
    # Whatever finished is kept even if a title can't start.
    clients = clients if isinstance(clients, list) else [clients]
    out, todo, running, tries, dead = [], [], {}, {}, set()
    for t in titles:  # searches someone ran in the last few hours: reuse, no Apify run
        hit = _cached(actor_id, base, t)
        if hit is None:
            todo.append(t)
        else:
            out += hit
    finished = len(titles) - len(todo)  # titles answered from saved results count as done
    _progress(finished, len(titles))
    def free_key():
        busy = [sum(1 for c, _ in running.values() if c == i) for i in range(len(clients))]
        ok = [i for i in range(len(clients)) if i not in dead and busy[i] < 5]
        return min(ok, key=lambda i: busy[i]) if ok else None

    while todo or running:
        while todo and (ci := free_key()) is not None:
            t = todo.pop(0)
            try:
                r = clients[ci].actor(actor_id).start(run_input={**base, "keyword": [t]}, memory_mbytes=1024,
                                                      max_total_charge_usd=0.5, run_timeout=timedelta(seconds=1500))
                running[r["id"] if isinstance(r, dict) else r.id] = (ci, t)
            except Exception as e:
                msg = str(e).lower()
                tries[t] = tries.get(t, 0) + 1
                if any(w in msg for w in ("usage", "credit", "monthly", "limit exceeded", "payment", "402", "403")) \
                        and "concurrent" not in msg:
                    dead.add(ci)  # this key is out of credit (or refused): use the others
                    print(f"  Apify key {ci + 1} can't run searches now ({str(e)[:90]}); using the other keys")
                    if tries[t] < 3 and len(dead) < len(clients):
                        todo.insert(0, t)
                        continue
                elif running and tries[t] < 3:  # likely the 5-at-once limit: try again when a slot frees up
                    todo.insert(0, t)
                    break
                print(f"  search for '{t}' couldn't start: {e}")
        for rid in list(running):
            ci, title = running[rid]
            client = clients[ci]
            r = client.run(rid).get()
            st = r["status"] if isinstance(r, dict) else r.status
            if st in ("READY", "RUNNING"):
                continue
            ds = r["defaultDatasetId"] if isinstance(r, dict) else r.default_dataset_id
            items = list(client.dataset(ds).list_items().items)
            if st == "SUCCEEDED":
                _save_cache(actor_id, base, title, items)  # only complete searches are shared
            else:
                print(f"  one search ended as {st}; keeping what it found")
            out += items
            del running[rid]
            finished += 1
            _progress(finished, len(titles))
        if running:
            time.sleep(5)
    return out


def from_apify(cfg_src):
    from datetime import timedelta
    from apify_client import ApifyClient
    tokens = [t for t in (os.environ.get("APIFY_TOKENS") or os.environ["APIFY_TOKEN"]).split(",") if t.strip()]
    clients = [ApifyClient(t.strip()) for t in tokens]
    client = clients[0]
    out = []
    for s in cfg_src:
        if "PASTE" in s["actor_id"]:
            print(f"  skip apify source '{s['name']}': actor_id not set")
            continue
        if "cheap_scraper/" in s["actor_id"]:
            items = cheap_scraper_runs(clients, s["actor_id"], s.get("input", {}))
        else:
            run = client.actor(s["actor_id"]).call(run_input=s.get("input", {}), run_timeout=timedelta(seconds=900))
            ds = run["defaultDatasetId"] if isinstance(run, dict) else run.default_dataset_id
            items = list(client.dataset(ds).list_items().items)
        for it in items:
            out.append(make(
                s["name"],
                _pick(it, ["title", "jobTitle", "position"]),
                _pick(it, ["companyName", "company", "company_name"]),
                _pick(it, ["location", "jobLocation"]),
                _pick(it, ["jobUrl", "url", "link", "applyUrl"]),
                _pick(it, ["postedDate", "postedAt", "publishedAt", "postedDate", "listedAt", "datePosted"]),
                _pick(it, ["descriptionText", "description", "jobDescription", "descriptionHtml"]),
                _pick(it, ["companyLogo", "company_logo", "logo", "companyLogoUrl"]), listing_extras(it)))
    return out


def from_greenhouse(tokens):
    out = []
    for t in tokens:
        r = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{t}/jobs?content=true", timeout=30)
        if r.status_code != 200:
            print(f"  greenhouse '{t}': HTTP {r.status_code}")
            continue
        for j in r.json().get("jobs", []):
            out.append(make(f"greenhouse:{t}", j.get("title"), t, (j.get("location") or {}).get("name", ""),
                            j.get("absolute_url"), j.get("updated_at"), j.get("content")))
    return out


def from_lever(slugs):
    out = []
    for s in slugs:
        r = requests.get(f"https://api.lever.co/v0/postings/{s}?mode=json", timeout=30)
        if r.status_code != 200:
            print(f"  lever '{s}': HTTP {r.status_code}")
            continue
        for j in r.json():
            ts = j.get("createdAt")
            posted = datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat() if ts else ""
            out.append(make(f"lever:{s}", j.get("text"), s, (j.get("categories") or {}).get("location", ""),
                            j.get("hostedUrl"), posted, j.get("descriptionPlain") or j.get("description")))
    return out


def fetch_all(cfg):
    src = cfg["sources"]
    jobs = []
    for name, fn, arg in (("apify", from_apify, src.get("apify")),
                          ("greenhouse", from_greenhouse, src.get("greenhouse")),
                          ("lever", from_lever, src.get("lever"))):
        if not arg:
            continue
        try:
            got = fn(arg)
            print(f"  {name}: {len(got)} jobs")
            jobs += got
        except Exception as e:
            print(f"  {name} failed: {e}")
    return jobs
