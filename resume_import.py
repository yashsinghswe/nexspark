"""Turn an uploaded resume (PDF, DOCX or text) into the master resume bank, using the user's own AI keys.
The model is told to copy facts only; the user reviews and edits the result before searching."""
import io, re

PROMPT = """Convert the resume below into JSON. Copy facts exactly as written: never invent, embellish,
add numbers, skills, employers or dates. Reply with JSON only, in this shape:
{"name": str,
 "contact": "one line: city | email | phone | main links",
 "headlines": {track: "short professional headline"},
 "summaries": {track: "3-4 sentence summary built only from the resume"},
 "skills": {"category name": ["skill", ...]},
 "experience": [{"title": str, "company": str, "dates": str, "note": str or "",
                 "projects": [{"name": str, "bullets": [str, ...]}]}],
 "education": [{"degree": str, "school": str, "dates": str}],
 "profile": {"summary": "2-3 factual sentences for job matching: field, years of experience, strongest skills, location",
             "job_titles": ["8 job titles this person should search for, at their level, most suitable first"],
             "title_keywords": ["8-15 lowercase words or phrases found in titles of suitable jobs"],
             "locations": ["city, country from the resume"],
             "years_experience": number of years of full-time paid work (not internships or study), 0 if none,
             "city": "the person's city from the resume, or empty", "country": "their country, or empty",
             "nearby_cities": ["2-5 major job-market cities within commuting distance of that city"],
             "links": {"linkedin": "", "github": "", "portfolio": ""} copied from the resume, empty if absent,
             "why_looking": "one first-person sentence on the kind of role they want next, based only on the resume"}}
Rules: "track" keys are 1 or 2 short lowercase words naming the person's main career directions
(for example "backend" or "data"); give a headline and a summary for each. Keep every bullet's wording and numbers.
If a job has no separate projects, use one project whose name is the job title. Put personal or academic projects
in one extra experience entry with title "Projects". Project names must be unique."""


def extract_text(filename, data):
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        from pypdf import PdfReader
        return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)
    if name.endswith(".docx"):
        from docx import Document
        d = Document(io.BytesIO(data))
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts)
    if name.endswith((".txt", ".md")):
        return data.decode("utf-8", "replace")
    raise ValueError("Upload a PDF, DOCX or TXT file")


def _slug(s):
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")[:20] or "main"


def normalize(raw):
    """Shape the model's reply into a valid master resume with unique bullet ids."""
    out = {"name": str(raw.get("name") or ""), "contact": str(raw.get("contact") or "")}
    heads, sums = raw.get("headlines") or {}, raw.get("summaries") or {}
    tracks = list(dict.fromkeys(_slug(k) for k in list(sums) + list(heads))) or ["main"]
    out["headlines"] = {t: str(next((v for k, v in heads.items() if _slug(k) == t), "")) for t in tracks}
    out["summaries"] = {t: str(next((v for k, v in sums.items() if _slug(k) == t), "")) for t in tracks}
    out["skills"] = {str(k): [str(x) for x in v if x] for k, v in (raw.get("skills") or {}).items() if isinstance(v, list)}
    seen, exp = set(), []
    for i, e in enumerate(raw.get("experience") or []):
        projs = []
        for j, p in enumerate(e.get("projects") or [{"name": e.get("title"), "bullets": e.get("bullets") or []}]):
            nm = str(p.get("name") or e.get("title") or f"Project {j + 1}")
            if nm in seen:
                nm = f"{nm} ({e.get('company') or i + 1})"
            seen.add(nm)
            bl = [{"id": f"e{i + 1}p{j + 1}b{k + 1}", "text": str(b if isinstance(b, str) else b.get("text", ""))}
                  for k, b in enumerate(p.get("bullets") or [])]
            projs.append({"name": nm, "bullets": [b for b in bl if b["text"].strip()]})
        exp.append({"title": str(e.get("title") or ""), "company": str(e.get("company") or ""),
                    "dates": str(e.get("dates") or ""), "note": str(e.get("note") or ""), "projects": projs})
    out["experience"] = exp
    out["education"] = [{"degree": str(x.get("degree") or ""), "school": str(x.get("school") or ""),
                         "dates": str(x.get("dates") or "")} for x in raw.get("education") or [] if isinstance(x, dict)]
    prof = raw.get("profile") or {}
    return out, prof


def convert(router, text):
    text = re.sub(r"[ \t]+", " ", text).strip()
    if len(text) < 200:
        raise ValueError("Could not read enough text from this file. If it is a scanned image, upload a DOCX or text version.")
    # copying facts needs no careful writing: the fast model reads a resume in seconds. Thinking models spend
    # part of max_tokens before replying, so leave room for the whole reply.
    raw = router.json("fast", PROMPT, "RESUME:\n" + text[:16000], max_tokens=16000)
    if not isinstance(raw, dict):
        raise ValueError("The AI reply was not in the expected format. Try again.")
    return normalize(raw)


def _k(s):
    return re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()


def merge(master, add):
    """Add everything new from `add` into `master` without removing or changing what is already there.
    Returns counts of what was added."""
    ids = {b["id"] for e in master.get("experience") or [] for p in e.get("projects") or [] for b in p["bullets"]}
    names = {_k(p["name"]) for e in master.get("experience") or [] for p in e.get("projects") or []}
    n = {"roles": 0, "projects": 0, "bullets": 0, "skills": 0}

    def nid():
        i = len(ids) + 1
        while f"x{i}" in ids:
            i += 1
        ids.add(f"x{i}")
        return f"x{i}"

    exp = master.setdefault("experience", [])
    for e in add.get("experience") or []:
        same = next((x for x in exp if (_k(x.get("company")) and _k(x.get("company")) == _k(e.get("company")))
                     or (_k(x.get("title")) == "projects" == _k(e.get("title")))), None)
        if not same:
            same = {**e, "projects": []}
            exp.append(same); n["roles"] += 1
        for p in e.get("projects") or []:
            cur = next((q for q in same["projects"] if _k(q["name"]) == _k(p["name"])), None)
            if not cur:
                nm = p["name"] if _k(p["name"]) not in names else f"{p['name']} ({e.get('company') or 'more'})"
                names.add(_k(nm))
                cur = {"name": nm, "bullets": []}
                same["projects"].append(cur); n["projects"] += 1
            have = {_k(b["text"]) for b in cur["bullets"]}
            for b in p.get("bullets") or []:
                if _k(b["text"]) and _k(b["text"]) not in have:
                    have.add(_k(b["text"]))
                    cur["bullets"].append({"id": nid(), "text": b["text"]}); n["bullets"] += 1
    sk = master.setdefault("skills", {})
    allsk = {_k(s) for v in sk.values() for s in v}
    for cat, v in (add.get("skills") or {}).items():
        for s in v:
            if _k(s) not in allsk:
                allsk.add(_k(s)); sk.setdefault(cat, []).append(s); n["skills"] += 1
    edu = master.setdefault("education", [])
    for x in add.get("education") or []:
        if x.get("degree") and not any(_k(y.get("degree")) == _k(x["degree"]) for y in edu):
            edu.append(x)
    return n


def convert_dump(router, text):
    text = re.sub(r"[ \t]+", " ", text).strip()
    if len(text) < 40:
        raise ValueError("Paste a bit more about your work first.")
    raw = router.json("fast", PROMPT + "\nThe text may be rough notes or a long list of everything the person has done, "
                      "not a resume: still copy every role, project and bullet it gives.",
                      "RESUME:\n" + text[:30000], max_tokens=16000)
    if not isinstance(raw, dict):
        raise ValueError("The AI reply was not in the expected format. Try again.")
    return normalize(raw)[0]
