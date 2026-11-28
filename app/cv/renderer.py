"""CV generation: structured client data -> HTML template -> clean PDF.

Rendering strategy (documented in docs/cv_pipeline.md):

  Client dict ──jinja2──► HTML (print CSS, A4, single column, ATS-safe)
                        │
                        ├─► xhtml2pdf (default; pure-python, no system deps)
                        └─► reportlab platypus (fallback if xhtml2pdf is absent
                                                or chokes on a character)

Design decisions:
  * The template holds layout only; copy comes from config/issuer settings.
  * `barriers` and `accommodations` are NEVER passed to the template — they are
    confidential support notes, not CV content (privacy §9).
  * Output is deterministic: same client + same template version => same bytes,
    which is what lets Flow B skip regeneration (fingerprint check) and keeps
    the dedupe logic honest.
  * The PDF is stored under runtime/cv/<client_code>/<fingerprint>.pdf and then
    attached to the CRM record; the local path is a cache, the CRM is master.
"""
from __future__ import annotations

import hashlib
import html
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app.core.config import REPO_ROOT
from app.core.errors import PermanentError
from app.core.models import Client, slug

log = logging.getLogger("jpa.cv")

TEMPLATE_DIR = REPO_ROOT / "app" / "cv" / "templates"
TEMPLATE_VERSION = "cv-2026-01"
MAX_BULLET_WORDS = 28


def _bullet_split(duties: str, max_words: int = MAX_BULLET_WORDS) -> list[str]:
    """Turn a paragraph of duties into tidy CV bullets, split on sentences/then."""
    text = (duties or "").strip()
    if not text:
        return []
    text = re.sub(r"\s+", " ", text)
    parts = [p.strip(" .;") for p in re.split(r"(?<=[.!?])\s+|;\s+|\s+then\s+", text) if p.strip(" .;")]
    if len(parts) == 1 and len(parts[0].split()) > max_words:
        words = parts[0].split()
        parts = [" ".join(words[i:i + max_words]) for i in range(0, len(words), max_words)]
    bullets = []
    for part in parts:
        words = part.split()
        if len(words) > max_words:  # truncate defensively, never silently drop content
            part = " ".join(words[:max_words]) + "…"
        bullets.append(part[0].upper() + part[1:] if part else part)
    return bullets


def _years_experience(client: Client) -> int:
    """Sum non-overlapping year ranges -> a defensible experience figure."""
    spans: list[tuple[int, int]] = []
    for entry in client.work_history:
        start = re.search(r"(19|20)\d{2}", entry.start or "")
        end_txt = (entry.end or "").strip().lower()
        end = re.search(r"(19|20)\d{2}", end_txt)
        if not start:
            continue
        s_year = int(start.group())
        e_year = int(end.group()) if end else (
            datetime.now(timezone.utc).year if end_txt in {"present", "current", "now", ""}
            else s_year)
        if e_year >= s_year:
            spans.append((s_year, e_year))
    spans.sort()
    total, current = 0, None
    for s_year, e_year in spans:
        if current is None:
            current = [s_year, e_year]
        elif s_year <= current[1]:
            current[1] = max(current[1], e_year)
        else:
            total += current[1] - current[0]
            current = [s_year, e_year]
    if current:
        total += current[1] - current[0]
    return total


def _headline(client: Client) -> str:
    """Most recent job title + top two skills -> an ATS-friendly headline."""
    latest = client.work_history[0] if client.work_history else None
    parts = []
    if latest and latest.job_title:
        parts.append(latest.job_title)
    skills = client.skills[:3]
    if skills:
        parts.append(", ".join(s.title() for s in skills))
    return " · ".join([p for p in parts if p])


def _summary(client: Client) -> str:
    bits = []
    latest = client.work_history[0] if client.work_history else None
    if latest and latest.job_title:
        role = latest.job_title.lower()
        where = f" at {latest.employer}" if latest.employer else ""
        bits.append(f"Experienced {role}{where}.")
    elif latest and latest.duties:
        bits.append("Experienced in a hands-on operational role, most recently: "
                    f"{latest.duties.split('.')[0].strip()}.")
    years = _years_experience(client)
    if years >= 2:
        bits.append(f"Around {years} years of practical experience.")
    if client.skills:
        bits.append(f"Key strengths include {', '.join(client.skills[:4])}.")
    if client.certifications:
        bits.append(f"Certified in {', '.join(client.certifications[:3])}.")
    if client.availability:
        bits.append(f"Available {client.availability.lower()}.")
    if client.preferred_job_types:
        bits.append(f"Seeking {', '.join(client.preferred_job_types[:2]).lower()} work.")
    return " ".join(bits)


def render_html(client: Client, *, issuer: str = "Job Placement Assistant",
                generated_at: datetime | None = None,
                max_bullet_words: int = MAX_BULLET_WORDS) -> str:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
        undefined=StrictUndefined,
        trim_blocks=True, lstrip_blocks=True,
    )
    env.globals["job_bullets"] = lambda duties: _bullet_split(duties, max_bullet_words)
    template = env.get_template("cv.html.j2")
    when = generated_at or datetime.now(timezone.utc)
    return template.render(
        client=client,
        headline=_headline(client),
        summary=_summary(client),
        issuer=issuer,
        generated_at=when.strftime("%d %B %Y"),
        consent=client.consent_share_cv,
        consent_date=(client.consent_at or "")[:10],
        template_version=TEMPLATE_VERSION,
    )


# --------------------------------------------------------------------------- #
# PDF backends
# --------------------------------------------------------------------------- #
def _html_to_pdf_xhtml2pdf(html_text: str, out_path: Path) -> None:
    from xhtml2pdf import pisa  # imported lazily so the core stays importable

    with out_path.open("wb") as fh:
        status = pisa.CreatePDF(html_text, dest=fh, encoding="utf-8")
    if status.err:
        raise PermanentError(f"xhtml2pdf reported {status.err} error(s)")


def _html_to_pdf_reportlab(html_text: str, out_path: Path) -> None:
    """Minimal, robust fallback: re-flow the HTML text with reportlab platypus."""
    from reportlab.lib.colors import HexColor
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer

    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html_text, flags=re.S | re.I)
    # capture simple structure before flattening
    name = re.search(r'<div class="name">(.*?)</div>', text, re.S)
    headline = re.search(r'<div class="headline">(.*?)</div>', text, re.S)

    sheet = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=sheet["BodyText"], fontName="Helvetica",
                          fontSize=9.4, leading=12.4, alignment=TA_LEFT, spaceAfter=3)
    h2 = ParagraphStyle("h2", parent=sheet["Heading2"], fontName="Helvetica-Bold",
                        fontSize=10.2, leading=13, textColor=HexColor("#10243d"),
                        spaceBefore=8, spaceAfter=3)
    name_style = ParagraphStyle("name", fontName="Helvetica-Bold", fontSize=20, leading=23,
                                textColor=HexColor("#10243d"), spaceAfter=2)

    story: list[Any] = []
    if name:
        story.append(Paragraph(html.escape(re.sub("<[^>]+>", "", name.group(1)).strip()), name_style))
    if headline:
        story.append(Paragraph(f"<b>{html.escape(re.sub('<[^>]+>', '', headline.group(1)).strip())}</b>", body))
    story.append(Spacer(1, 3 * mm))

    def clean(fragment: str) -> str:
        fragment = re.sub(r"<li>(.*?)</li>", r"• \1<br/>", fragment, flags=re.S)
        fragment = re.sub(r"</(p|div|h2|tr|ul)>", "<br/>", fragment, flags=re.I)
        fragment = re.sub(r"<[^>]+>", "", fragment)
        fragment = html.unescape(fragment)
        fragment = re.sub(r"[ \t]+", " ", fragment)
        lines = [ln.strip() for ln in fragment.splitlines() if ln.strip()]
        return "<br/>".join(html.escape(ln) for ln in lines)

    # split on h2 headings so sections keep hierarchy
    chunks = re.split(r'(<h2[^>]*>.*?</h2>)', text, flags=re.S | re.I)
    for chunk in chunks:
        if not chunk.strip():
            continue
        if re.match(r"<h2", chunk.strip(), re.I):
            title = re.sub(r"<[^>]+>", "", chunk).strip().upper()
            story.append(Paragraph(html.escape(title), h2))
        else:
            cleaned = clean(chunk)
            if cleaned:
                story.append(Paragraph(cleaned, body))

    doc = SimpleDocTemplate(str(out_path), pagesize=A4,
                            leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm,
                            title="CV", author="Job Placement Assistant")
    doc.build(story)




def render_pdf(html_text: str, out_path: Path, *, backend: str = "auto") -> dict[str, Any]:
    """Render HTML -> PDF. Tries xhtml2pdf, falls back to reportlab."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    used = backend
    if backend in ("auto", "xhtml2pdf"):
        try:
            _html_to_pdf_xhtml2pdf(html_text, out_path)
            used = "xhtml2pdf"
        except Exception as exc:  # noqa: BLE001 - deliberate fallback
            if backend == "xhtml2pdf":
                raise
            log.warning("xhtml2pdf failed (%s) — falling back to reportlab", exc)
            _html_to_pdf_reportlab(html_text, out_path)
            used = "reportlab"
    else:
        _html_to_pdf_reportlab(html_text, out_path)
        used = "reportlab"
    if not out_path.exists() or out_path.stat().st_size < 400:
        raise PermanentError("PDF render produced no usable output")
    data = out_path.read_bytes()
    return {"path": str(out_path), "bytes": len(data), "backend": used,
            "sha256": hashlib.sha256(data).hexdigest(), "pages": data.count(b"/Type /Page") or 1}


def generate_cv(client: Client, *, out_dir: Path, issuer: str = "Job Placement Assistant",
                backend: str = "auto", force: bool = False,
                max_bullet_words: int = MAX_BULLET_WORDS) -> dict[str, Any]:
    """Full pipeline. Returns metadata incl. whether it was skipped (idempotent)."""
    filename = f"{slug(client.full_name) or 'candidate'}-cv.pdf"
    folder = out_dir / (slug(client.client_code) or "clients")
    out_path = folder / f"{client.cv_fingerprint}-{filename}"
    if out_path.exists() and not force:
        data = out_path.read_bytes()
        return {"document_id": f"cv_{client.cv_fingerprint}",
                "filename": filename, "path": str(out_path), "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(), "backend": "cached",
                "skipped": True, "fingerprint": client.cv_fingerprint,
                "template_version": TEMPLATE_VERSION}
    html_text = render_html(client, issuer=issuer, max_bullet_words=max_bullet_words)
    folder.mkdir(parents=True, exist_ok=True)
    html_path = out_path.with_suffix(".html")
    html_path.write_text(html_text, encoding="utf-8")
    info = render_pdf(html_text, out_path, backend=backend)
    return {
        "document_id": f"cv_{client.cv_fingerprint}",
        "filename": filename,
        "path": info["path"],
        "html_path": str(html_path),
        "bytes": info["bytes"],
        "sha256": info["sha256"],
        "pages": info["pages"],
        "backend": info["backend"],
        "skipped": False,
        "fingerprint": client.cv_fingerprint,
        "template_version": TEMPLATE_VERSION,
    }
