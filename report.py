"""Generates output/<date>/review.html: ranked shortlist with diffs, answers, outreach."""
import html, json, yaml
from pathlib import Path

CSS = """body{font-family:system-ui,sans-serif;max-width:900px;margin:24px auto;padding:0 14px;color:#1a1a1a;background:#fafafa}
.card{background:#fff;border:1px solid #ddd;border-radius:10px;padding:14px 16px;margin:14px 0}
.A{border-left:6px solid #1a7f37}.B{border-left:6px solid #bf8700}.s{float:right;font-size:22px;font-weight:700}
small,.m{color:#555}.warn{color:#9a3412;font-size:13px}.d{background:#f4f4f4;border-radius:6px;padding:6px 10px;margin:4px 0;font-size:13px}
.o{text-decoration:line-through;color:#777}.n{color:#116329}pre{white-space:pre-wrap;background:#f4f4f4;padding:8px;border-radius:6px;font-size:13px}
details{margin:6px 0}code{background:#eee;padding:1px 5px;border-radius:4px}"""


def e(x):
    return html.escape(str(x or ""))


def write(rows, out_dir, answers_path):
    ans = yaml.safe_load(Path(answers_path).read_text()) if Path(answers_path).exists() else {}
    cards = []
    for r in rows:
        m = r["meta"]
        diff = "".join(
            f"<div class='d'><div class='o'>{e(b['original'])}</div><div class='n'>{e(b['text'])}</div></div>"
            for p in m.get("projects", []) for b in p["bullets"] if b["text"] != b["original"]) or "<small>No bullets reworded.</small>"
        warns = "".join(f"<div class='warn'>⚠ {e(w)}</div>" for w in m.get("warnings", []))
        cards.append(f"""<div class='card {r['tier']}'><span class='s'>{r['score']}</span>
<h3>{e(r['title'])} <small>at {e(r['company'])}</small></h3>
<div class='m'>{e(r['location'])} · {e(r['source'])} · track: {e(r['track'])} · id <code>{e(r['id'])}</code></div>
<p>{e(m.get('verdict'))}</p>
<div class='m'>Gaps: {e(', '.join(m.get('gaps', [])) or 'none')} · Red flags: {e(', '.join(m.get('red_flags', [])) or 'none')}</div>
{warns}
<p><a href='{e(r['url'])}' target='_blank'>Open job &amp; apply</a> · <a href='{e(r['file'])}'>Tailored resume (.docx)</a></p>
<details><summary>What changed vs master resume</summary>{diff}</details>
{f"<details><summary>Cover note</summary><pre>{e(m['cover_note'])}</pre></details>" if m.get('cover_note') else ''}
{f"<details><summary>Referral / recruiter message</summary><pre>{e(m['outreach'])}</pre></details>" if m.get('outreach') else ''}
<small>After applying: <code>python pipeline.py mark {e(r['id'])} applied</code></small></div>""")
    answers = "".join(f"<div><b>{e(k)}:</b> {e(v)}</div>" for k, v in ans.items() if not isinstance(v, dict))
    page = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Job shortlist</title><style>{CSS}</style><h2>Shortlist ({len(rows)})</h2>"
            f"<details><summary>My screening answers</summary><div class='card'>{answers}</div></details>" + "".join(cards))
    p = Path(out_dir) / "review.html"
    p.write_text(page)
    return p
