"""Builds a tailored, ATS-friendly single-column .docx from the master resume bank and
runs a truth check so the model cannot add skills, tools, or numbers you don't have."""
import re
from docx import Document
from docx.enum.text import WD_TAB_ALIGNMENT
from docx.shared import Inches, Pt

NUM = re.compile(r"\d[\d,\.]*\+?%?")


def _nums(t):
    return {n.strip(".,") for n in NUM.findall(t)}


def _vocab(master):
    parts = list((master.get("summaries") or {}).values())
    for v in master["skills"].values():
        parts += v
    for e in master["experience"]:
        for p in e["projects"]:
            parts += [b["text"] for b in p["bullets"]] + [p["name"]]
    return set(re.findall(r"[a-z0-9\-\+]+", " ".join(parts).lower()))


STOP = set("""a an and or the of to in on for with by at as from into over per via is are was were be been being this that these
those it its their our your we you they he she i my me us them who which what when where how than then so such not no
across within using used use built build led lead made make worked work helped help team teams new more most also all
each both other any some through about after before during while under up out""".split())
WORD = re.compile(r"[a-z0-9][a-z0-9\-\+\.#/]*")


def _words(t):
    return {w.strip(".-/") for w in WORD.findall(t.lower())} - {""}


def _master_text(master):
    parts = [master.get("name", "")] + list((master.get("summaries") or {}).values()) + list((master.get("headlines") or {}).values())
    for cat, v in (master.get("skills") or {}).items():
        parts += [cat] + list(v)  # category names are your own headings ("Speech & ML")
    for e in master.get("experience") or []:
        parts += [e.get("title") or "", e.get("company") or "", e.get("note") or ""]
        for p in e.get("projects") or []:
            parts += [p["name"]] + [b["text"] for b in p["bullets"]]
    for ed in master.get("education") or []:
        parts += [str(x) for x in ed.values() if isinstance(x, str)]
    return " ".join(parts)


def _vocab(master):
    return _words(_master_text(master))


def _squash(t):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\+#\.]+", " ", t.lower())).strip()


def _plural(q):
    """Regex for a squashed phrase that also accepts the last word with or without a plural 's'."""
    q = q.rstrip("s") if len(q) > 3 and q.endswith("s") and not q.endswith("ss") else q
    return r"(^| )" + re.escape(q) + r"s?( |$)"


def _has(text, kw):
    q = _squash(kw)
    return bool(q) and re.search(_plural(q), _squash(text)) is not None


def _content(text):
    """Meaningful words of a bullet (for checking that a rewrite kept the original's details)."""
    return {w for w in _words(text) - STOP if len(w) > 2}


BANNED_INFER = re.compile(r"\d|certif|degree|licen|year|senior|lead|manager|bachelor|master|phd|english|hindi|"
                          r"aws|azure|gcp|google cloud", re.I)


# Degrees, education status, years and certifications are facts, not keywords: they are printed only
# in Education, exactly as the master has them, and never added to skills, summary, headline or bullets.
CRED = re.compile(r"\b(degree|degrees|bachelor|bachelors|master'?s|b\.?\s?tech|m\.?\s?tech|"
                  r"b\.?\s?sc|m\.?\s?sc|mba|bca|mca|ph\.?\s?d|diploma|graduat\w*|undergrad\w*|pursuing|"
                  r"university|college|cgpa|gpa|certif\w*|licen[cs]\w*|years?|yrs)\b", re.I)
# words that turn a skill into a phrase ("Python Programming", "SQL Fundamentals", "agent project")
FILLER = {"programming", "fundamentals", "basics", "based", "skills", "skill", "knowledge", "proficiency",
          "experience", "expertise", "understanding", "familiarity", "project", "projects", "prototypes",
          "development", "concepts", "strong", "solid", "hands-on", "good", "excellent", "working"}


# Ordinary words that are often capitalised in job ads ("Software Development"): never names of tools,
# products or employers, so they are not claims that need proof.
GENERIC = set("""software development developer developers engineering engineer engineers applications application
systems system solutions solution platform platforms services service products product technology technologies
data intelligence artificial machine learning deep models model research design architecture architect
integration automation operations infrastructure enterprise cloud web mobile backend frontend full stack
production pipelines pipeline workflows workflow tools tooling science scientist analytics analysis
security quality testing deployment delivery innovation digital business customer customers client clients
team teams agile scalable modern advanced applied generative conversational intelligent""".split())


def _num_nouns(text):
    """'1,000+ resumes' -> {'1,000+ resumes'}: a number and the word it counts."""
    return {f"{m.group(1)} {m.group(2).lower()}" for m in
            re.finditer(r"(\d[\d,\.]*\+?%?)\s+([A-Za-z][A-Za-z\-]+)", text or "")}


def _edu_terms(text):
    return {m.group(0).lower() for m in CRED.finditer(text or "")}


# Standard short and long forms of the same term: a resume that says one has said the other.
ALIASES = [("genai", "generative ai"), ("gen ai", "generative ai"), ("llm", "large language model"),
           ("llms", "large language models"), ("rag", "retrieval augmented generation"), ("nlp", "natural language processing"),
           ("ml", "machine learning"), ("ai", "artificial intelligence"), ("asr", "automatic speech recognition"),
           ("asr", "speech recognition"), ("tts", "text to speech"), ("vad", "voice activity detection"),
           ("api", "application programming interface"), ("apis", "application programming interfaces"),
           ("ci cd", "continuous integration"), ("k8s", "kubernetes"), ("js", "javascript"), ("ts", "typescript")]


def _with_aliases(sq):
    """Squashed master text plus the other form of every abbreviation or long form it contains."""
    add = [b if re.search(r"(^| )" + re.escape(a) + r"( |$)", sq) else a for a, b in ALIASES
           if re.search(r"(^| )" + re.escape(a) + r"( |$)", sq) or re.search(r"(^| )" + re.escape(b) + r"( |$)", sq)]
    return sq + " | " + " | ".join(add)


def _split_kw(kw):
    """'FastAPI, PostgreSQL, and Docker' -> ['FastAPI', 'PostgreSQL', 'Docker']."""
    parts = [x.strip(" .;:") for x in re.split(r",|;|\band\b|\bor\b", kw) if x.strip(" .;:")]
    return parts if len(parts) > 1 else [kw.strip()]


def _clean_skill(kw, have):
    """Drop filler words; None if nothing new is left (empty, or already one of the candidate's skills)."""
    words = [re.sub(r"-based$", "", w, flags=re.I) for w in kw.split() if w.lower().strip("-") not in FILLER]
    k = " ".join(words).strip(" -")
    trimmed = k.lower() != kw.lower().strip()
    if (not k or len(k) < 2 or k.lower() in have or CRED.search(k)
            or (trimmed and " " not in k and k.islower())):  # "agent project" -> "agent": too vague to list
        return None
    return k


def check_inferred(master, t, jd, missing):
    """Skills the job wants that the resume implies but doesn't state. Each must name a real bullet,
    appear in the job, be short, and not be a credential, a number or a cloud platform. At most 4."""
    bank = {b["id"] for e in master.get("experience") or [] for p in e.get("projects") or [] for b in p["bullets"]}
    names = {b["id"]: p["name"] for e in master.get("experience") or [] for p in e.get("projects") or [] for b in p["bullets"]}
    jdq, out, seen = _squash(jd or ""), [], set()
    for i in t.get("inferred") or []:
        if not isinstance(i, dict):
            continue
        k, bid, why = str(i.get("keyword") or "").strip(), str(i.get("bullet_id") or ""), str(i.get("reason") or "").strip()
        if (not k or k.lower() in seen or bid not in bank or len(k.split()) > 4 or BANNED_INFER.search(k)
                or not re.search(_plural(_squash(k)), jdq) or not why):
            continue
        seen.add(k.lower())
        out.append({"keyword": k, "bullet_id": bid, "project": names[bid], "reason": why[:200]})
    return out[:4]


def match_keywords(master, t, jd):
    """Keep only job keywords the master really shows: the keyword itself, or the model's quoted evidence,
    must appear in the master, and the keyword must appear in the job description."""
    mt, jdq = _with_aliases(_squash(_master_text(master))), _squash(jd or "")
    ok, missing, seen = [], [], set()
    items = []
    for k in t.get("keywords") or []:
        kw = (k.get("keyword") if isinstance(k, dict) else str(k) or "").strip()
        ev = (k.get("evidence") or "") if isinstance(k, dict) else ""
        parts = _split_kw(kw)  # a quote proves a part of a list only if it names that part
        items += [(x, ev if len(parts) == 1 or _has(ev, x) else "") for x in parts]
    for kw, ev in items:
        ev = _squash(ev)
        if not kw or kw.lower() in seen or len(kw) > 60 or CRED.search(kw):
            continue
        seen.add(kw.lower())
        if jdq and not re.search(_plural(_squash(kw)), jdq):
            continue  # not actually in this job's text
        if re.search(_plural(_squash(kw)), mt) or (len(ev) >= 3 and ev in mt):
            ok.append(kw)
        else:
            missing.append(kw)
    for m in [x for m in t.get("missing") or [] if isinstance(m, str) for x in _split_kw(m)]:
        if m.strip() and m.lower() not in seen and not CRED.search(m) and (not jdq or _squash(m) in jdq):
            seen.add(m.lower()); missing.append(m.strip())
    # skills from the master that the job names, even if the model skipped them
    for v in (master.get("skills") or {}).values():
        for sk in v:
            q = _squash(sk)
            if q and sk.lower() not in seen and re.search(r"(^| )" + re.escape(q) + r"( |$)", jdq):
                seen.add(sk.lower()); ok.append(sk)
    return ok[:25], missing[:25]


def validate(master, t, jd="", title=""):
    """Returns (clean_tailored, warnings). Drops anything not grounded in the master."""
    warns, vocab = [], _vocab(master)
    bank = {b["id"]: b["text"] for e in master["experience"] for p in e["projects"] for b in p["bullets"]}
    sums = master.get("summaries") or {}
    all_text = " ".join(bank.values()) + " " + " ".join(sums.values())
    allowed_nums = _nums(all_text)
    allowed_skills = {s.lower(): s for v in master["skills"].values() for s in v}
    fam = {f.lower() for f in master.get("familiar") or []}  # "a little": only ever listed as Familiar With
    fam_in = lambda text, orig="": [f for f in fam if _has(text, f) and not _has(orig, f)]
    matched, missing = match_keywords(master, t, jd)
    inferred = check_inferred(master, t, jd, missing)
    inf_kw = {i["keyword"].lower() for i in inferred}
    missing = [m for m in missing if m.lower() not in inf_kw]
    ok_words = vocab | {w for k in matched + [i["keyword"] for i in inferred] for w in _words(k)}
    mt_q = _with_aliases(_squash(_master_text(master)))
    ok_words |= _words(mt_q)  # long and short forms of terms you have ("ML" -> "Machine Learning")
    title_words = _words(title or "")

    def known(w):
        lw = w.lower()
        return (lw in ok_words or lw.rstrip("s") in ok_words or lw + "s" in ok_words or lw in STOP
                or lw in title_words or lw in GENERIC or lw.rstrip("s") in GENERIC)

    def unsupported(text):
        """Job-description terms, or capitalised names, that neither the master nor a verified keyword backs.
        A job phrase made only of words your resume already uses ("LLM delivery") is not a new claim."""
        bad = [k for k in missing if _squash(k) and _has(text, k) and not re.search(_plural(_squash(k)), mt_q)
               and not all(known(x) for x in _squash(k).split())]
        # Capitalised words that look like names of tools, products or employers. A capital at the start of a
        # sentence or bullet is just grammar ("Implemented", "Led"), and words from the job's own title
        # ("Junior", "Developer") describe the role, not a claim.
        for m in re.finditer(r"\b[A-Z][A-Za-z0-9\-\+\.]{2,}\b", text):
            w = m.group(0)
            before = text[:m.start()].rstrip()
            starts_sentence = not before or before[-1] in ".:;!?|-\u2013\u2014("
            if starts_sentence and w[1:].islower():
                continue
            if known(w) or w in bad:
                continue
            if "/" in w and all(known(x) for x in w.split("/") if x):  # "AI/ML": both parts are yours
                continue
            head_, _, tail_ = w.partition("-")  # "Git-driven", "RAG-based": a term you have plus a plain word
            if tail_ and tail_.replace("-", "").isalpha() and tail_.islower() and (
                    head_.lower() in ok_words or head_.lower() in title_words):
                continue
            bad.append(w)
        return bad

    # summary: check sentence by sentence and leave out only the ones that claim something the resume
    # doesn't show, so the job's keywords in the rest of the rewrite are kept
    base = sums.get(t.get("track_used")) or next(iter(sums.values()), "")
    summ = t.get("summary") or base
    master_nn = _num_nouns(all_text)

    def summary_problem(x):
        if _nums(x) - allowed_nums:
            return f"a number your resume doesn't have {sorted(_nums(x) - allowed_nums)[:3]}"
        if u := unsupported(x):
            return f"terms your resume doesn't show {u[:4]}"
        if sw := _num_nouns(x) - master_nn:
            return f"a number counting something else {sorted(sw)[:3]}"
        if _edu_terms(x) - _edu_terms(base):
            return "a description of your education"
        if fam_in(x, base):
            return f"a skill you know only a little {fam_in(x, base)[:3]}"
        return None

    if summ != base:
        kept, dropped = [], []
        for x in re.split(r"(?<=[.!?])\s+(?=[A-Z])", summ.strip()):
            (dropped.append(why) if (why := summary_problem(x)) else kept.append(x))
        if not kept:
            warns.append(f"summary: the rewrite had {dropped[0]}; kept your original summary")
            summ = base
        elif dropped:
            summ = " ".join(kept)
            warns += [f"summary: left out a sentence with {d}" for d in dropped]
    heads = master.get("headlines") or {}
    head = t.get("headline") or ""
    orig_head = heads.get(t.get("track_used")) or next(iter(heads.values()), "")

    def head_ok(x):
        return not (_nums(x) - allowed_nums or unsupported(x) or _edu_terms(x) or fam_in(x, orig_head))

    if head and not head_ok(head):
        # "Role | A, B, C": drop only the items that fail; keep the original if the role itself fails
        role, _, rest = head.partition("|")
        items = [x.strip() for x in re.split(r",|\|", rest) if x.strip()]
        good = [x for x in items if head_ok(x)]
        if role.strip() and head_ok(role) and good:
            head = f"{role.strip()} | {', '.join(good)}"
            warns.append(f"headline: left out {[x for x in items if not head_ok(x)]}")
        else:
            warns.append("headline used terms your resume doesn't show; used your original headline")
            head = orig_head
    t = {**t, "headline": head}
    # skills: job-relevant first, verified keywords added on top
    skills = {}
    for cat, items in (t.get("skills") or {}).items():
        keep = []
        for i in items:
            if not isinstance(i, str):
                continue
            own = allowed_skills.get(i.lower()) or next(  # "Python Programming" -> your "Python"
                (v for k, v in allowed_skills.items() if re.search(r"(^| )" + re.escape(_squash(k)) + r"( |$)", _squash(i))), None)
            if own and own not in keep:
                keep.append(own)
        if keep:
            skills[cat] = keep
    if not skills:
        skills = {c: list(v) for c, v in master["skills"].items() if v}
    jl = (jd or "").lower()
    skills = {c: sorted(v, key=lambda x: x.lower() not in jl) for c, v in
              sorted(skills.items(), key=lambda cv: -sum(x.lower() in jl for x in cv[1]))}
    have = {x.lower() for v in skills.values() for x in v}
    extra = []
    for k in matched + [i["keyword"] for i in inferred]:
        c = _clean_skill(k, have) if len(k.split()) <= 4 else None
        if c and c.lower() in fam:
            continue  # stays in Familiar With
        if c and c.lower() not in {e.lower() for e in extra}:
            extra.append(c)
    extra = [k for k in extra if not any(o != k and _has(o, k) for o in extra)]
    if extra:
        skills = {"Key Skills": extra[:10], **skills}
    if fam:  # "a little" skills: only in their own group, at the end
        skills = {c: [x for x in v if x.lower() not in fam] for c, v in skills.items() if c != "Familiar With"}
        skills = {c: v for c, v in skills.items() if v}
        skills["Familiar With"] = [x for x in master.get("familiar") or []]
    # bullets
    out_proj = []
    names = {p["name"]: p for e in master["experience"] for p in e["projects"]}
    for pr in t.get("projects") or []:
        if pr.get("name") not in names:
            continue
        bl = []
        for b in (pr.get("bullets") or [])[:4]:
            src = bank.get(b.get("id"))
            if not src:
                continue
            text = b.get("text") or src
            if _nums(text) - _nums(src):
                warns.append(f"bullet {b['id']}: unsupported numbers {sorted(_nums(text) - _nums(src))}; used original wording")
                text = src
            elif text != src and (u := unsupported(text)):
                warns.append(f"bullet {b['id']}: terms your resume doesn't show {u[:4]}; used original wording")
                text = src
            elif text != src and _edu_terms(text) - _edu_terms(src):
                text = src
            elif text != src and fam_in(text, src):
                warns.append(f"bullet {b['id']}: used a skill you know only a little {fam_in(text, src)[:3]}; used original wording")
                text = src
            elif text != src:
                # A change is only worth making if it adds a job keyword the bullet lacked,
                # and it must not drop what the original said.
                # keep only true substitutions: the job's term now stands where the candidate's own words were
                # Worked out here, not taken from the model's own list (it rarely fills one in): a verified job
                # keyword (or a skill inferred from this very bullet) that the new wording has and the original lacked.
                mine = [i["keyword"] for i in inferred if i["bullet_id"] == b.get("id")]
                gained = [k for k in dict.fromkeys(matched + mine) if _has(text, k) and not _has(src, k)]
                kept = _content(src) and len(_content(src) & _content(text)) / len(_content(src))
                if not gained:
                    text = src
                elif kept is not None and kept < 0.75:
                    warns.append(f"bullet {b['id']}: the rewrite dropped details from your original; used original wording")
                    text = src
                else:
                    b = {**b, "added": gained}
            bl.append({"id": b["id"], "text": text, "original": src, "added": b.get("added", []) if text != src else []})
        if bl:
            out_proj.append({"name": pr["name"], "bullets": bl})
    if not out_proj:
        out_proj = [{"name": p["name"], "bullets": [{**b, "original": b["text"]} for b in p["bullets"][:3]]}
                    for p in names.values()]
        warns.append("no valid tailored bullets; used default selection")
    placed = {k.lower(): pr["name"] for pr in out_proj for x in pr["bullets"] for k in x.get("added", [])}
    for i in inferred:
        i["where"] = "Experience: " + placed[i["keyword"].lower()] if i["keyword"].lower() in placed else "Key Skills"
    return {**t, "summary": summ, "skills": skills, "projects": out_proj, "inferred": inferred,
            "keywords_matched": matched, "keywords_missing": missing}, warns


ACCENT = "1F3A5F"  # dark blue: headings and name; prints well in black and white too
GREY = "555555"


def build_docx(master, t, path):
    """One-page-style, single-column resume (ATS-safe: real text, no tables or text boxes)."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import RGBColor

    d = Document()
    s = d.sections[0]
    s.left_margin = s.right_margin = Inches(0.65)
    s.top_margin = s.bottom_margin = Inches(0.55)
    st = d.styles["Normal"]
    st.font.name, st.font.size = "Calibri", Pt(10.5)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")
    st.paragraph_format.space_after = Pt(1)
    st.paragraph_format.line_spacing = 1.05
    lb = d.styles["List Bullet"]
    lb.font.size = Pt(10.5)
    lb.paragraph_format.left_indent = Inches(0.22)
    lb.paragraph_format.first_line_indent = Inches(-0.16)
    lb.paragraph_format.space_after = Pt(1.5)

    def run(p, text, bold=False, italic=False, size=None, color=None):
        r = p.add_run(text)
        r.bold, r.italic = bold, italic
        if size:
            r.font.size = Pt(size)
        if color:
            r.font.color.rgb = RGBColor.from_string(color)
        return r

    def para(text="", center=False, before=0, after=None, **k):
        p = d.add_paragraph()
        if text:
            run(p, text, **k)
        if center:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(before)
        if after is not None:
            p.paragraph_format.space_after = Pt(after)
        return p

    def rule(p):
        """Thin line under a section heading."""
        ppr = p._p.get_or_add_pPr()
        bdr = OxmlElement("w:pBdr")
        b = OxmlElement("w:bottom")
        for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "1"), ("w:color", ACCENT)):
            b.set(qn(k), v)
        bdr.append(b)
        ppr.append(bdr)

    def heading(txt):
        p = para(txt, bold=True, size=11, color=ACCENT, before=9, after=4)
        rule(p)

    def left_right(left, right, before=0, size=None):
        p = para(before=before, after=0)
        p.paragraph_format.tab_stops.add_tab_stop(Inches(7.2), WD_TAB_ALIGNMENT.RIGHT)
        for i, (txt, bold) in enumerate(left):
            run(p, txt, bold=bold, size=size)
        if right:
            run(p, "\t" + right, color=GREY, size=size)
        return p

    para(master["name"], bold=True, size=20, color=ACCENT, center=True, after=1)
    if t.get("headline"):
        para(t["headline"], size=11, center=True, after=1)
    para(master["contact"], size=9.5, color=GREY, center=True, after=2)
    heading("SUMMARY")
    para(t["summary"], after=0)
    heading("SKILLS")
    for cat, items in t["skills"].items():
        p = para(after=1)
        run(p, f"{cat}: ", bold=True)
        run(p, ", ".join(items))
    heading("EXPERIENCE")
    owner = {p["name"]: i for i, e in enumerate(master["experience"]) for p in e.get("projects", [])}
    first = True
    for i, e in enumerate(master["experience"]):
        mine = [pr for pr in t["projects"] if owner.get(pr["name"]) == i]
        left = [(e.get("title") or "", True)] + ([(", " + e["company"], False)] if e.get("company") else [])
        left_right(left, e.get("dates") or "", before=0 if first else 6)
        first = False
        if e.get("note"):
            para(e["note"], italic=True, size=9.5, color=GREY, after=1)
        for pr in mine:
            if len(e.get("projects", [])) > 1 or pr["name"] != e.get("title"):
                para(pr["name"], bold=True, italic=True, size=10.5, before=3, after=1)
            for b in pr["bullets"]:
                d.add_paragraph(b["text"], style="List Bullet")
    heading("EDUCATION")
    for ed in master["education"]:  # printed exactly as the master has it, never tailored
        left = [(ed.get("degree") or "", True)] + ([(", " + ed["school"], False)] if ed.get("school") else [])
        left_right(left, ed.get("dates") or "")
    d.core_properties.title = f"{master.get('name', '')} Resume".strip()
    d.save(path)
