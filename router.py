"""LLM router: routes by task, falls back across providers/keys, tracks cooldowns and
daily caps, caches responses. Rotates across providers and keys you legitimately own.
It does not create or farm accounts."""
import collections, hashlib, json, os, re, sys, threading, time
from datetime import datetime, timedelta, timezone
from openai import (OpenAI, RateLimitError, APIStatusError, APIConnectionError, APITimeoutError)


class AllBusy(Exception):
    pass


# Free AI quotas (Gemini and others) reset at midnight US Pacific time (1:30 PM IST, 12:30 PM in US summer),
# so a "day" of usage is counted in Pacific time.
from zoneinfo import ZoneInfo
PT = ZoneInfo("America/Los_Angeles")


def _day():
    return datetime.now(PT).strftime("%Y-%m-%d")


def _midnight():
    n = datetime.now(PT)
    return (n.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()


def _kid(name, key, model=None):
    """Usage id of one key; per model too when the provider limits each model separately."""
    return f"{name}:{hashlib.sha256(key.encode()).hexdigest()[:10]}" + (f":{model}" if model else "")


def parse_json(text):
    """Pull the first JSON object/array out of a model reply."""
    text = re.sub(r"```(?:json)?", "", text)
    m = re.search(r"(\{.*\}|\[.*\])", text, re.S)
    if not m:
        raise ValueError("no JSON in reply")
    return json.loads(m.group(1))


class Router:
    def __init__(self, cfg, db, env=None, shared_db=None):
        """shared_db: another workspace's database whose keys this user may use (keys shared by an admin).
        Usage of those keys is recorded there, so the owner's daily caps cover everyone using them."""
        env = env if env is not None else os.environ
        self.cfg, self.db = cfg, db
        self.key_db, self.shared = {}, set()
        self.max_wait = cfg.get("max_wait_seconds", 90)
        self.providers, self._clients = {}, {}
        # Several threads share one router: the lock guards the database and the counters below.
        self.lock = threading.RLock()
        self.inflight = collections.Counter()           # calls running now, per key and model
        self.starts = collections.defaultdict(collections.deque)  # call start times in the last minute
        for name, p in cfg["providers"].items():
            keys = [k.strip() for k in env.get(p.get("keys_env", ""), "").split(",") if k.strip()]
            from store import get_keys
            keys += [k for _, _, k in get_keys(db, name)]
            if shared_db is not None:
                for _, _, k in get_keys(shared_db, name):
                    if k not in keys:
                        keys.append(k)
                        self.key_db[_kid(name, k)] = shared_db  # by key; a model suffix is added per call
                        self.shared.add((name, k))
            keys = list(dict.fromkeys(keys))
            if not keys and p.get("no_key"):
                keys = ["none"]
            if keys:
                self.providers[name] = {**p, "keys": keys}

    # ---- usage bookkeeping ----
    def _db(self, kid):
        return self.key_db.get(":".join(kid.split(":")[:2]), self.db)

    def _mkid(self, name, p, key, model):
        return _kid(name, key, model if p.get("model_caps") else None)

    def _cap(self, p, model):
        return (p.get("model_caps") or {}).get(model, p.get("daily_cap_per_key"))

    def _models(self, p, task):
        """The task's model, then the provider's fallback model for that task (if any)."""
        ms = [p["models"].get(task, p["models"]["default"])]
        fb = (p.get("fallback") or {}).get(task)
        if fb:
            ms.append(p["models"].get(fb, p["models"]["default"]))
        return list(dict.fromkeys(ms))

    def _row(self, kid):
        with self.lock:
            return self._row_locked(kid)

    def _row_locked(self, kid):
        r = self._db(kid).execute("select day,calls,cooldown_until,strikes,note from usage where kid=?", (kid,)).fetchone()
        if not r:
            return {"calls": 0, "cool": 0.0, "strikes": 0, "note": ""}
        if r[0] != _day():
            return {"calls": 0, "cool": r[2], "strikes": 0, "note": r[4]}
        return {"calls": r[1], "cool": r[2], "strikes": r[3], "note": r[4]}

    def _save(self, kid, calls, cool, strikes, note=""):
        with self.lock:
            self._save_locked(kid, calls, cool, strikes, note)

    def _save_locked(self, kid, calls, cool, strikes, note=""):
        d = self._db(kid)
        d.execute("insert or replace into usage values(?,?,?,?,?,?)", (kid, _day(), calls, cool, strikes, note))
        d.commit()

    def status(self):
        """Per-key state for the UI. 'remaining' is vs YOUR daily cap; providers do not expose true quota."""
        out, now = [], time.time()
        for name, p in self.providers.items():
            model = p["models"].get("quality", p["models"]["default"])
            cap = self._cap(p, model)
            for k in p["keys"]:
                r = self._row(self._mkid(name, p, k, model))
                if cap and r["calls"] >= cap:
                    st = "exhausted"
                elif r["cool"] > now:
                    st = "invalid" if r["note"] else ("exhausted" if r["strikes"] >= 4 else "cooling")
                else:
                    st = "ok"
                out.append({"provider": name, "key": k, "shared": (name, k) in self.shared, "masked": "local (no key)" if k == "none" else "…" + k[-4:],
                            "calls": r["calls"], "cap": cap, "remaining": None if not cap else max(cap - r["calls"], 0),
                            "state": st, "cooldown_s": max(0, int(r["cool"] - now)), "note": r["note"]})
        return out

    def usage_report(self):
        out = []
        for name, p in self.providers.items():
            for k in p["keys"]:
                for m in dict.fromkeys(self._models(p, "quality") + self._models(p, "fast")):
                    r = self._row(self._mkid(name, p, k, m))
                    cool = max(0, int(r["cool"] - time.time()))
                    out.append(f"{name} {m} key …{k[-4:] if k != 'none' else 'local'}: {r['calls']} calls today"
                               + (f", cooling {cool}s" if cool else ""))
        return out

    # ---- selection ----
    def _pick(self, task):
        """First usable (provider, key, model). Tasks listed in `stay_on_provider` never move past the first
        provider the user has keys for: when its models run out the work waits for the daily reset instead of
        being done by a weaker provider."""
        now, soonest = time.time(), None
        for name in self.cfg["routing"][task]:
            p = self.providers.get(name)
            if not p:
                continue
            for model in self._models(p, task):
                busy = False  # a key of this model is only at its per-minute limit: wait for it, don't downgrade
                cap = self._cap(p, model) or 10 ** 9
                kid = lambda k: self._mkid(name, p, k, model)
                rpm = (p.get("model_rpm") or {}).get(model)
                for key in sorted(p["keys"], key=lambda k: self._row(kid(k))["calls"] + self.inflight[kid(k)]):
                    k_id, r = kid(key), self._row(kid(key))
                    if r["calls"] + self.inflight[k_id] >= cap:
                        soonest = min(soonest or _midnight(), _midnight())
                        continue
                    if r["cool"] > now:
                        soonest = min(soonest or r["cool"], r["cool"])
                        continue
                    if rpm:  # free tiers limit calls started per minute
                        q = self.starts[k_id]
                        while q and q[0] < now - 60:
                            q.popleft()
                        if len(q) >= rpm:
                            soonest = min(soonest or q[0] + 60, q[0] + 60)
                            busy = True
                            continue
                    return name, p, key, model, None
                if busy:
                    return None, None, None, None, soonest
            if task in (self.cfg.get("stay_on_provider") or []):
                break
        return None, None, None, None, soonest

    def _client(self, name, p, key):
        ck = (name, key)
        if ck not in self._clients:
            self._clients[ck] = OpenAI(base_url=p["base_url"], api_key=key if key != "none" else "local")
        return self._clients[ck]

    # ---- main call ----
    def complete(self, task, system, user, max_tokens=1500):
        ck = hashlib.sha256(f"{task}|{system}|{user}".encode()).hexdigest()
        with self.lock:
            hit = self.db.execute("select v from cache where k=?", (ck,)).fetchone()
        if hit:
            return hit[0]
        if not self.providers:
            raise AllBusy("No LLM keys configured. Fill GEMINI_KEYS / GROQ_KEYS / OPENROUTER_KEYS in .env")
        while True:
            with self.lock:  # choose a key and reserve it, so parallel calls don't all take the same one
                name, p, key, model, soonest = self._pick(task)
                if name:
                    kid = self._mkid(name, p, key, model)
                    self.inflight[kid] += 1
                    self.starts[kid].append(time.time())
            if not name:
                wait = (soonest or time.time()) - time.time()
                if wait <= self.max_wait:
                    time.sleep(min(max(wait, 1), 10))
                    continue
                raise AllBusy(f"All providers busy or capped; next free in ~{int(wait / 60)} min. "
                              "Progress is saved: re-run later and it resumes.")
            try:
                r = self._client(name, p, key).chat.completions.create(
                    model=model, max_tokens=max_tokens, timeout=300,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
                text = r.choices[0].message.content or ""
                with self.lock:
                    row = self._row_locked(kid)
                    self._save_locked(kid, row["calls"] + 1, 0.0, 0, "")
                    # per-user record of AI calls, split into own keys and keys shared by an admin
                    self.db.execute("insert into usage_log values(?,?,?,1) on conflict(day, provider, shared) "
                                    "do update set calls=calls+1", (_day(), name, int(self._db(kid) is not self.db)))
                    self.db.execute("insert or replace into cache values(?,?)", (ck, text))
                    self.db.commit()
                if not (p.get("model_rpm") or {}).get(model):  # no per-minute limiter for this model: pace calls
                    time.sleep(p.get("delay_seconds", 2))
                return text
            except RateLimitError:
                row = self._row(kid)
                s = row["strikes"] + 1
                cool = time.time() + min(60 * 2 ** (s - 1), 3600) if s < 4 else _midnight()
                self._save(kid, row["calls"], cool, s)
                print(f"  [{name}] rate limited (strike {s}); switching", file=sys.stderr)
            except APIStatusError as e:
                row = self._row(kid)
                if e.status_code in (400, 401, 403, 404):
                    print(f"  [{name}] {e.status_code} for model '{model}': check key/model name "
                          f"(run check-llm). Disabled for 1h.", file=sys.stderr)
                    self._save(kid, row["calls"], time.time() + 3600, row["strikes"], f"HTTP {e.status_code} (model '{model}' or key)")
                else:
                    self._save(kid, row["calls"], time.time() + 30, row["strikes"])
            except (APIConnectionError, APITimeoutError):
                row = self._row(kid)
                self._save(kid, row["calls"], time.time() + 30, row["strikes"])
            finally:  # the call is over, whatever happened: free its slot
                with self.lock:
                    self.inflight[kid] -= 1

    def json(self, task, system, user, max_tokens=1500, retries=1):
        last = None
        for _ in range(retries + 1):
            text = self.complete(task, system, user, max_tokens)
            try:
                return parse_json(text)
            except Exception as e:
                last = e
                with self.lock:
                    self.db.execute("delete from cache where k=?",
                                    (hashlib.sha256(f"{task}|{system}|{user}".encode()).hexdigest(),))
                    self.db.commit()
                user += "\n\nReturn ONLY valid JSON, nothing else."
        raise ValueError(f"model did not return valid JSON: {last}")
