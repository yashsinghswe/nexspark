"""Confirmed skills: answers to "Have you used X?" questions, kept per user in facts.json.

Levels:
  work     - used it in a job          -> a real skill: Key Skills, and the AI may work it into that role's bullets
  project  - used it in a side project -> same, linked to the projects section
  little   - some exposure             -> listed only as "Familiar with", never in bullets, summary or headline
  no       - not used                  -> remembered so the question is never asked again

Degrees, certifications, years and job titles are never asked about (the checker's CRED rule covers them)."""
import json, re, time
from pathlib import Path

LEVELS = ("work", "project", "little", "no")
FAMILIAR = "Familiar With"
CONFIRMED = "Confirmed Skills"


def load(home):
    try:
        data = json.loads((Path(home) / "facts.json").read_text())
        return [f for f in data if isinstance(f, dict) and f.get("skill") and f.get("level") in LEVELS]
    except (OSError, ValueError):
        return []


def save(home, facts):
    p = Path(home) / "facts.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(facts, indent=1, ensure_ascii=False))
    tmp.replace(p)


def key(skill):
    return re.sub(r"\s+", " ", str(skill).strip().lower())


def upsert(home, skill, level, where="", note="", job=""):
    facts = [f for f in load(home) if key(f["skill"]) != key(skill)]
    if level != "remove":
        facts.append({"skill": str(skill).strip()[:60], "level": level, "where": str(where or "")[:120],
                      "note": str(note or "").strip()[:200], "job": str(job or ""), "ts": time.time()})
    save(home, facts)
    return facts


def answered(home):
    return {key(f["skill"]) for f in load(home)}


def merge(master, facts):
    """The resume as the checker and the AI should see it: confirmed skills added as skills,
    "a little" ones in their own Familiar With group and also listed under master["familiar"]."""
    m = json.loads(json.dumps(master))
    skills = m.setdefault("skills", {})
    have = {s.lower() for v in skills.values() for s in v}
    yes = [f["skill"] for f in facts if f["level"] in ("work", "project") and f["skill"].lower() not in have]
    little = [f["skill"] for f in facts if f["level"] == "little" and f["skill"].lower() not in have]
    if yes:
        skills[CONFIRMED] = yes
    if little:
        skills[FAMILIAR] = little
    m["familiar"] = little
    m["confirmed_notes"] = [{"skill": f["skill"], "used_in": f.get("where") or ("a job" if f["level"] == "work" else "a project"),
                             "how": f.get("note") or ""} for f in facts if f["level"] in ("work", "project")]
    return m
