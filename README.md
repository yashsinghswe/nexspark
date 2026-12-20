# nexSpark: job matching with honest, tailored resumes

A personal tool that finds jobs that fit your profile, scores them honestly, writes a
truthful tailored resume for each good match, and gives you a local web page to review
everything. **It never submits an application.** You open the job, check the materials and
click submit yourself.

Built for Yash Singh (GenAI and Speech AI engineer, Delhi) but driven by plain config files,
so it can be pointed at any profile.

---

## 1. Why it works this way

- **Interviews come from fit and speed, not volume.** The agent narrows hundreds of postings
  to a short ranked list so you can apply early to the right ones.
- **Truthfulness is enforced in code.** Resume bullets come only from your master resume
  bank. Invented numbers, skills and bullets are stripped automatically and flagged.
- **Free-tier friendly.** Cheap rule-based filters run before any LLM call, responses are
  cached, and calls are spread across providers and keys with cooldown and cap tracking.
- **Account-safe.** The Apify actor reads public job pages without logging in, so your own
  LinkedIn account is never involved. The final submit stays manual.

## 2. What it does, step by step

```
Discover  ->  Pre-filter  ->  Score  ->  Tailor  ->  Review in UI  ->  You apply
(Apify,        (rules, no      (LLM,       (LLM +       (rank, diff,      (manual)
 Greenhouse,    LLM calls)      batched)    truth        download,
 Lever)                                      check)       mark status)
```

1. **Discover.** Pulls postings from the configured Apify actor and, optionally, from public
   Greenhouse and Lever company boards (free, no Apify credit).
2. **Pre-filter (no LLM).** Drops a job if any of these apply:
   - title contains none of `filters.title_include` or contains any of `filters.title_exclude`
   - location text matches none of `profile.locations_ok` (skipped when the job has no location)
   - the description states a minimum experience above `profile.max_years_required`
     (regex over phrases like "3+ years", "2-4 yrs")
   - posted more than `filters.max_age_days` ago (when a date is available)
   - description contains a `profile.dealbreakers` phrase
   - duplicate of a job already seen (same URL, or same normalised company + title)
   Filtered jobs are saved with a reason so they are never reprocessed.
3. **Score (LLM, "fast" task).** Jobs are scored in batches of `batch_size` (default 5) per
   call, 0-100, against your resume bank and profile. Each result includes the best track
   (`genai`, `speech` or `both`), must-have skills, gaps, red flags and a one-line verdict.
   Tiers: **A** >= 80, **B** >= 65, below that is stored as `low-fit` and not tailored.
4. **Tailor (LLM, "quality" task).** For every A and B job, the model selects and rewords up
   to 4 bullets per project from your master resume, orders projects by relevance, picks
   skills, and writes a headline and summary. Tier A jobs also get a short cover note and a
   recruiter/referral message (under 300 characters).
5. **Truth check (code, no LLM).** See section 6. Anything not grounded in your master resume
   is removed and shown as a warning.
6. **Build the resume.** A clean single-column, ATS-friendly `.docx` (Calibri 10.5) is written
   to `output/<date>/<score>-<company>-<title>.docx`.
7. **Review.** Everything shows up in the local UI (and in `output/<date>/review.html`).

## 3. Project layout

| File | Purpose |
|---|---|
| `server.py` | Local Flask web server and JSON API for the UI (localhost only, port 8765) |
| `static/index.html` | The single-page UI (Jobs, API keys, Apify, My answers) |
| `pipeline.py` | The core pipeline and command-line interface |
| `router.py` | LLM router: provider fallback, multi-key handling, cooldowns, caps, caching |
| `sources.py` | Job discovery: Apify actors, Greenhouse boards, Lever boards |
| `resume_builder.py` | Truth check (`validate`) and `.docx` generation (`build_docx`) |
| `report.py` | Writes the static `output/<date>/review.html` |
| `store.py` | SQLite schema and connection (`state.db`) |
| `master_resume.json` | Your resume bank: summaries, skills, every real bullet with an id |
| `config.yaml` | Profile, filters, sources, tiers, providers, models, routing |
| `answers.yaml` | Screening answers you write once (notice period, CTC, etc.) |
| `.env.example` | Optional environment variables for keys and the Apify token |
| `requirements.txt` | Python dependencies |

Created at runtime: `state.db` (all data), `output/<date>/` (resumes and review page).

## 4. Setup

Requirements: Python 3.9+ and an internet connection. No GPU is needed (LLM calls go to
cloud providers). Optional: Ollama for a local fallback model.

```bash
pip install -r requirements.txt
python server.py          # opens http://127.0.0.1:8765
```

First-run checklist:
1. **Add at least one LLM key** (API keys tab), then press **Test**.
   Free keys: Gemini at aistudio.google.com, Groq at console.groq.com,
   OpenRouter at openrouter.ai (use models tagged `:free`).
2. **Save your Apify token** (Apify tab). Get it at console.apify.com under
   Settings > Integrations.
3. **Fill every TODO in `answers.yaml`.** The agent never guesses these.
4. **Press "Preview jobs (no LLM)"** to check your sources and filters without spending any
   LLM quota, then press **Run search**.

Keys can also come from `.env` (`GEMINI_KEYS`, `GROQ_KEYS`, `OPENROUTER_KEYS`,
comma-separated, plus `APIFY_TOKEN`). Keys added in the UI and in `.env` are merged.

## 5. Using the UI

**Jobs tab.** Ranked cards (ready jobs first, then by score). Each card shows the score,
tier, track, verdict, gaps, red flags and warnings, plus:
- *Open job & apply*: the LinkedIn posting (guest data has no external apply link)
- *Resume .docx*: the tailored resume
- *Resume changes*: each reworded bullet, original struck through versus new text
- *Cover note* and *Recruiter message* (Tier A)
- *Job description*
- Buttons to mark **applied**, **interview** or **skip**
Filters: ready, applied, all. Counts show ready, applied, low-fit and pre-filtered totals.

**API keys tab.** Paste one or many keys per provider (comma or new line separated).
Each key shows:
- state: `ok`, `cooling` (temporary rate limit, with seconds left), `exhausted`, or `invalid`
- a bar and "N of CAP left today"
- **Test** (sends a 5-token request) and **Remove**
`invalid` shows the error, usually a stale model name in `config.yaml` or a bad key.

**Apify tab.** Token, actor ID, job titles, locations, posted-within, work type and max jobs
per run, with an estimated cost per run. Saved settings override `config.yaml` at run time.

**My answers tab.** Read-only view of `answers.yaml` for quick copy-paste while applying.

**Header buttons.** *Preview jobs (no LLM)* runs discovery and filters only and lists what
would be scored. *Run search* runs the full pipeline. A live log appears at the bottom.

## 6. The truth check

The tailoring model is told never to invent anything, but the code does not rely on that.
`resume_builder.validate` enforces:

- **Bullets:** each bullet must reference an `id` from `master_resume.json`. Unknown ids are
  dropped. If a reworded bullet contains a number not present in its source bullet, the
  original wording is used instead.
- **Summary:** if it contains a number not found anywhere in your master resume, the master
  summary for that track is used instead.
- **Skills:** only skills that appear in your master skill list survive; others are dropped
  and listed in a warning.
- **Unfamiliar terms:** capitalised words in a bullet that never appear in your master resume
  are flagged as "check unfamiliar terms" (a warning, not a removal).
- **Fallback:** if nothing valid remains, a default selection of your bullets is used.

Limits to know: this is a grounding check, not a proof. A bullet can still be reworded in a
way that overstates something without adding a new number or term. **Read the diff before
you apply.** Warnings are shown on every affected card.

## 7. The LLM router

All LLM calls go through `router.py`, which talks to any OpenAI-compatible endpoint.

- **Task routing.** `fast` (parsing and scoring, high volume) and `quality` (tailoring) have
  separate provider orders in `config.yaml` under `routing`. Default: fast uses
  groq, gemini, openrouter, ollama; quality uses gemini, groq, openrouter, ollama.
- **Key choice.** Within a provider it picks the key with the fewest calls today that is not
  cooling down and is under its cap.
- **Rate limits (HTTP 429).** Key goes into cooldown: 60 s, then 120 s, 240 s (doubling, up to
  1 hour). After 4 consecutive strikes it is treated as exhausted until 00:00 UTC.
- **Hard errors (400/401/403/404).** Usually a bad key or wrong model name. The key is disabled
  for 1 hour and the UI shows the error.
- **Connection errors and timeouts.** 30 s cooldown, then another provider is tried.
- **Daily caps.** `daily_cap_per_key` is *your* safety cap, not the provider's real limit.
  Providers do not report true remaining quota, so "left today" is measured against this cap.
  Raise or lower it after checking each provider's current limits.
- **Pacing.** `delay_seconds` per provider is slept after each successful call.
- **Caching.** Responses are cached by (task, prompt) in SQLite; identical requests are free.
- **When everything is busy.** If the soonest availability is within `max_wait_seconds`
  (default 90) it waits; otherwise the run stops cleanly. Progress is saved, so running again
  resumes: already scored jobs are kept, and any scored-but-untailored jobs are tailored first.
- **Ollama.** Optional local fallback (`http://localhost:11434/v1`, no key). It always appears
  in the key list; use **Test** to see whether it is actually running.

**Rotating keys, responsibly.** Use several keys across *different providers*, and extra
keys only if they legitimately belong to you. Creating multiple accounts to bypass free-tier
limits usually violates provider terms and risks bans on all of them.

Free model names and limits change often. If a key shows `invalid` with a 404, update the
model names under `providers` in `config.yaml`.

## 8. Apify actor

Preconfigured: **`leopoldsaint/linkedin-jobs-scraper`**
- Public LinkedIn job pages, no login or cookies (your LinkedIn account is not involved)
- Pricing at the time of writing: about $1.00 per 1,000 jobs on Apify's free tier
  (roughly 5,000 jobs inside the $5 monthly free credit); verify current pricing on its page
- Input used: `searchQueries`, `locations`, `postedWithin` (`24h`/`week`/`month`),
  `workType` (`any`/`remote`/`hybrid`/`onsite`), `fetchJobDetails`, `maxJobs`
- Output fields mapped by the agent: `title`, `companyName`, `location`, `jobUrl`,
  `postedDate`, `descriptionText`

Caution: when this was chosen the actor was new, with very few users and no ratings. Run
**Preview jobs** first. To switch actors, change the actor ID in the Apify tab; the agent also
recognises common field names (`jobTitle`, `company`, `url`, `description`, etc.), but a
different actor may need different input fields, so copy its example input from its Apify page.

Each search term is combined with each location, so more terms and locations means more
results (capped by `maxJobs`) and more cost. Keep `maxJobs` modest.

Free alternatives for target companies: add Greenhouse board tokens or Lever slugs under
`sources.greenhouse` and `sources.lever` in `config.yaml`. These use official public endpoints,
return full descriptions and use no Apify credit.

## 9. Configuration reference (`config.yaml`)

| Key | Meaning |
|---|---|
| `profile.summary` | Short description of you, sent to the scorer |
| `profile.locations_ok` | Location words that pass the filter (lowercase) |
| `profile.max_years_required` | Drop jobs requiring more than this many years |
| `profile.dealbreakers` | Phrases that reject a job outright |
| `filters.title_include / title_exclude` | Title keywords to require / reject |
| `filters.max_age_days` | Maximum posting age when a date is known |
| `sources.apify / greenhouse / lever` | Where jobs come from |
| `tiers` | Score thresholds for A and B |
| `batch_size` | Jobs scored per LLM call |
| `max_new_jobs_per_run` | Cap on jobs scored per run (controls quota use) |
| `providers.*` | base_url, keys_env, models (default/fast/quality), delay, daily cap |
| `routing.fast / routing.quality` | Provider order per task |
| `max_wait_seconds` | Longest the router will wait for a cooldown before stopping |

## 10. Your data files

**`master_resume.json`** is the source of truth for every claim. It holds both summaries
(`genai`, `speech`), skills by category, and experience as projects with bullets, each with
an `id`. To improve tailoring, add *true* bullets or alternative phrasings here, with new
unique ids. Keep numbers exactly as you can defend them in an interview.

**`answers.yaml`** holds notice period, current and expected CTC, relocation, start date and
a one-line reason for looking. Nothing is auto-filled into applications; the UI displays them
for you to copy.

## 11. Data and privacy

- Everything is stored locally. `state.db` (SQLite) has tables `jobs`, `cache`, `usage`,
  `keys`, `settings`.
- **API keys and the Apify token are stored in plain text in `state.db`.** Fine on your own
  computer; do not share, upload or commit that file or the project folder after use.
- The server binds to `127.0.0.1` only and has no login, so it is not reachable from other
  devices. Do not expose the port.
- Job text and your resume bank are sent to whichever LLM provider handles a call. Free tiers
  may use inputs for model improvement; check each provider's data policy.

## 12. Command line

```bash
python server.py                   # UI
python pipeline.py run --dry       # discover + filter only, no LLM calls
python pipeline.py run             # full run
python pipeline.py status          # job counts by status
python pipeline.py check-llm       # test every configured key
python pipeline.py mark <id> applied|interview|rejected|skip
python pipeline.py report          # regenerate output/<date>/review.html
```

Job statuses: `ready` (tailored, waiting for you), `applied`, `interview`, `rejected`, `skip`,
`low-fit` (scored below B), `filtered:<reason>` (dropped before scoring), `scored` (transient).

## 13. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| "No LLM keys configured" | Add a key in the UI or `.env` |
| Key shows `invalid` | Wrong key or stale model name; run Test, update `config.yaml` models |
| Run stops with "All providers busy" | Quotas used up. Wait or add keys/providers; re-run to resume |
| 0 jobs found | Token missing, actor ID wrong, or actor input fields mismatch; read the run log |
| Everything pre-filtered | Filters too strict; check the "Filtered out" counts in the log and relax `title_include`, `locations_ok` or `max_years_required` |
| "model did not return valid JSON" | Small free models sometimes fail; the router retries once. Use a stronger model for `quality` |
| Port 8765 in use | Change the port at the bottom of `server.py` |
| Resume looks generic | Add more specific true bullets to `master_resume.json` |

## 14. Known limitations

- LinkedIn guest data has no external apply link, so *Open job & apply* goes to the LinkedIn
  posting and you apply from there or via the company page.
- Scoring quality depends on the free model used. Treat scores as a ranking aid, not truth.
- Years-of-experience filtering is a regex over the description and can misread unusual wording.
- Single user, single machine, no authentication, no scheduler (runs are started by you).
- Scraping LinkedIn, even public pages, may conflict with its terms of service. You are
  responsible for how you use it; the design keeps your own account out of it and keeps the
  submit step manual.

## 15. Ideas for later

Scheduled daily runs and email or push digests; a UI editor for the master resume and
answers; Greenhouse/Lever company discovery; follow-up reminders and a response-rate
dashboard to tune filters; a multi-user version with accounts and per-user encrypted keys.

---

## Multi-user mode (accounts, invites, cloud)

The web server is now invite-only and multi-user. Each person has a private workspace
(`$JOBAGENT_DATA/users/<id>/`) with their own resume, screening answers, settings, AI keys, Apify token,
jobs and tailored resumes. Searches run as a separate process per user with only that user's keys;
server-level `.env` keys are never used for a user's run.

**First admin (local):**
```
python manage.py invite you@example.com --admin --copy-from .   # carries over this folder's data and .env keys
python server.py                                                 # open the printed link, set a password
```
**Invite others:** Users page in the app (admins only), or `python manage.py invite friend@example.com`.
Links are single-use and expire after 7 days. New users upload their resume (PDF/DOCX/TXT) on the
Resume page; their own AI key converts it, and they review it before searching.

**Deploy (any Docker host, e.g. Render, Railway, Fly.io or a VPS):**
- Build from the included `Dockerfile`. Mount a persistent disk at `/data`.
- Set `SECRET_KEY` (a long random string). HTTPS must be provided by the host (`COOKIE_SECURE=1` is set).
- Keep a single worker (the Dockerfile does): running searches are tracked in memory.
- `MAX_CONCURRENT_RUNS` (default 3) limits simultaneous searches on the server.
- Create the first admin inside the container: `python manage.py invite you@example.com --admin --base-url https://your-domain`.
- Personal files in this folder (`.env`, `state.db`, `config.yaml`, `master_resume.json`, `answers.yaml`,
  `output/`) are excluded from the image by `.dockerignore`.

**Invite emails:** set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` and `PUBLIC_URL`
(your site's address, used in the link). Without SMTP settings the app shows the link for you to send.

---

© 2026 Yash Singh. All rights reserved. Shared for review only; no license is granted to copy, modify or redistribute this code.
