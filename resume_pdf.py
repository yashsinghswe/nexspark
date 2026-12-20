"""Turns a tailored .docx resume (as written by resume_builder.build_docx) into a matching PDF.
Pure Python (reportlab), so it works on a small server without Word or LibreOffice."""
import io
import re
from pathlib import Path
from xml.sax.saxutils import escape

from docx import Document
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import HRFlowable, ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

FONT, BOLD, ITALIC, BOLD_ITALIC = "Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique"


def _runs(p):
    """Paragraph text as reportlab markup, keeping bold and italic runs."""
    out = []
    for r in p.runs:
        t = escape(r.text)
        if not t:
            continue
        if r.bold:
            t = f"<b>{t}</b>"
        if r.italic:
            t = f"<i>{t}</i>"
        out.append(t)
    return "".join(out)


ACCENT, GREY = colors.HexColor("#1F3A5F"), colors.HexColor("#555555")


SCALES = (1, 0.97, 0.94, 0.91, 0.88, 0.85)  # how far a resume may shrink to stay on one page


def _pages(pdf_bytes):
    return len(re.findall(rb"/Type\s*/Page[^s]", pdf_bytes))


def docx_to_pdf(src, dst):
    """Write the PDF on one page when a small shrink is enough; the .docx gets the same shrink."""
    doc = Document(str(src))
    for k in SCALES:
        buf = io.BytesIO()
        _build(doc, buf, k)
        if _pages(buf.getvalue()) <= 1:
            break
    else:
        k = 1  # far too long for one page: keep normal size rather than tiny text
        buf = io.BytesIO()
        _build(doc, buf, 1)
    if k < 1:
        _shrink_docx(src, k)
    Path(dst).write_bytes(buf.getvalue())  # written after the .docx so it stays the newer file
    return Path(dst)


def _shrink_docx(src, k):
    from docx.shared import Inches, Pt
    d = Document(str(src))
    if (d.core_properties.comments or "").startswith("onepage"):
        return  # shrunk once already
    d.core_properties.comments = f"onepage {k}"
    for name in ("Normal", "List Bullet"):
        try:
            st = d.styles[name]
        except KeyError:
            continue
        if st.font.size:
            st.font.size = Pt(round(st.font.size.pt * k, 1))
        pf = st.paragraph_format
        if pf.space_after is not None:
            pf.space_after = Pt(pf.space_after.pt * k)
    for p in d.paragraphs:
        pf = p.paragraph_format
        if pf.space_before is not None:
            pf.space_before = Pt(pf.space_before.pt * k)
        if pf.space_after is not None:
            pf.space_after = Pt(pf.space_after.pt * k)
        for r in p.runs:
            if r.font.size:
                r.font.size = Pt(round(r.font.size.pt * k, 1))
    for sec in d.sections:
        sec.top_margin = sec.bottom_margin = Inches(0.55 * max(k, 0.8))
        sec.left_margin = sec.right_margin = Inches(0.65 * max(k, 0.85))
    d.save(str(src))


def _build(doc, dst, k=1):
    S = lambda v: v * k
    base = ParagraphStyle("base", fontName=FONT, fontSize=S(10), leading=S(13), spaceAfter=S(1.5))
    styles = {
        "name": ParagraphStyle("name", parent=base, fontName=BOLD, fontSize=S(20), leading=S(24), alignment=TA_CENTER,
                               textColor=ACCENT, spaceAfter=S(2)),
        "center": ParagraphStyle("center", parent=base, fontSize=S(10.5), leading=S(13.5), alignment=TA_CENTER),
        "small_center": ParagraphStyle("sc", parent=base, fontSize=S(9), leading=S(11.5), alignment=TA_CENTER, textColor=GREY, spaceAfter=S(2)),
        "heading": ParagraphStyle("h", parent=base, fontName=BOLD, fontSize=S(10.5), leading=S(13), spaceBefore=S(9),
                                  spaceAfter=0, textColor=ACCENT),
        "project": ParagraphStyle("p", parent=base, fontName=BOLD_ITALIC, spaceBefore=S(3), spaceAfter=S(1)),
        "note": ParagraphStyle("n", parent=base, fontName=ITALIC, fontSize=S(9), leading=S(11.5), textColor=GREY),
        "bullet": ParagraphStyle("b", parent=base, leading=S(12.8), spaceAfter=S(1.2)),
        "right": ParagraphStyle("r", parent=base, alignment=2, textColor=GREY),
    }
    flow, bullets, first, jobs = [], [], True, 0

    def flush():
        if bullets:
            flow.append(ListFlowable([ListItem(b, leftIndent=13, value="\u2022", bulletFontSize=S(10.5), bulletFontName=FONT) for b in bullets],
                                     bulletType="bullet", start="\u2022", leftIndent=13, bulletFontSize=S(10.5), bulletFontName=FONT,
                                     bulletOffsetY=0))
            bullets.clear()

    width = A4[0] - 1.3 * max(k, 0.85) * inch - 12  # frame padding
    for p in doc.paragraphs:
        text = _runs(p)
        if not p.text.strip():
            continue
        if p.style.name.startswith("List"):
            bullets.append(Paragraph(text, styles["bullet"]))
            continue
        flush()
        runs = [r for r in p.runs if r.text.strip()]
        size = next((r.font.size.pt for r in p.runs if r.font.size), None)
        if first:
            flow.append(Paragraph(text, styles["name"])); first = False
        elif p.alignment == 1:
            flow.append(Paragraph(text, styles["small_center"] if size and size < 10 else styles["center"]))
        elif p.text.isupper() and all(r.bold for r in runs):
            flow.append(Paragraph(text, styles["heading"]))
            flow.append(HRFlowable(width="100%", thickness=0.7, color=ACCENT, spaceBefore=S(1.5), spaceAfter=S(4)))
            jobs = 0
        elif "\t" in p.text:  # "Title, Company<TAB>Dates": left and right on one line
            right = p.text.partition("\t")[2].strip()
            left = "".join((f"<b>{escape(r.text)}</b>" if r.bold else escape(r.text)) for r in p.runs
                           if "\t" not in r.text)
            t = Table([[Paragraph(left, base), Paragraph(escape(right), styles["right"])]],
                      colWidths=[width * 0.74, width * 0.26])
            t.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                                   ("TOPPADDING", (0, 0), (-1, -1), S(5) if jobs else 0),
                                   ("BOTTOMPADDING", (0, 0), (-1, -1), 1), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
            flow.append(t)
            jobs += 1
        elif runs and all(r.italic for r in runs) and all(r.bold for r in runs):
            flow.append(Paragraph(escape(p.text), styles["project"]))
        elif runs and all(r.italic for r in runs):
            flow.append(Paragraph(escape(p.text), styles["note"]))
        else:
            flow.append(Paragraph(text, base))
    flush()
    name = doc.paragraphs[0].text.strip() if doc.paragraphs else ""
    SimpleDocTemplate(dst, pagesize=A4, leftMargin=0.65 * max(k, 0.85) * inch, rightMargin=0.65 * max(k, 0.85) * inch,
                      topMargin=0.55 * max(k, 0.8) * inch, bottomMargin=0.55 * max(k, 0.8) * inch,
                      title=f"{name} Resume".strip(), author=name).build(flow)
