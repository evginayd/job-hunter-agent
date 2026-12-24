"""Render a tailored CV to HTML in the candidate's own design, then to a one-page PDF with headless Edge/Chrome."""

from __future__ import annotations

import html
import logging
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from pypdf import PdfReader

from jobhunter.profile import Entry, Profile
from jobhunter.tailoring import TailoredCV, TailoredEntry

log = logging.getLogger(__name__)

# The design of the candidate's existing CVs (Documents/cv-source/cv_*.html).
CSS = """
  @page { size: A4; margin: 0; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { background: #fff; }
  body {
    width: 210mm; min-height: 297mm; padding: 31.5pt 42.5pt 36pt;
    font-family: Carlito, Calibri, "Segoe UI", sans-serif; font-size: 9pt; line-height: 1.25;
    color: #1a1a1a; position: relative;
  }
  a { color: #1f4fae; text-decoration: none; }
  header { text-align: center; min-height: 80pt; }
  /* Room for the photo on the left, mirrored on the right so the text stays centred. */
  header.with-photo { padding: 0 86pt; }
  header img { position: absolute; left: 42.7pt; top: 31.5pt; width: 79.5pt; height: 79.5pt; border-radius: 50%; }
  h1 { font-size: 24pt; font-weight: 700; line-height: 1; letter-spacing: 0.2pt; }
  .title { font-size: 11.5pt; color: #555; margin-top: 3pt; line-height: 1.15; text-wrap: balance; }
  .contact { font-size: 9.19pt; color: #333; margin-top: 3pt; line-height: 1.38; }
  h2 {
    font-size: 11.5pt; font-weight: 700; color: #1d3a73; text-transform: uppercase;
    border-bottom: 0.75pt solid #b9c3d6; padding-bottom: 1pt; margin: 9pt 0 4.5pt;
  }
  .entry { margin-bottom: 3.5pt; }
  .row { display: flex; justify-content: space-between; align-items: baseline; }
  .row b { font-size: 10pt; }
  .date { font-size: 9.19pt; color: #555; white-space: nowrap; margin-left: 8pt; }
  .meta { font-style: italic; font-size: 8.89pt; color: #444; margin-top: 1.5pt; }
  ul { padding-left: 15pt; margin-top: 2pt; }
  li { margin-bottom: 0.5pt; }
  .skills p { margin-bottom: 1.6pt; }
"""

HEADINGS = {
    "en": {"summary": "Professional Summary", "experience": "Experience", "projects": "Projects",
           "education": "Education", "skills": "Tech Stack"},
    "tr": {"summary": "Profesyonel Özet", "experience": "Deneyim", "projects": "Projeler",
           "education": "Eğitim", "skills": "Teknolojiler"},
}

_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")


def inline(text: str) -> str:
    """Escape text, then turn [label](url) and **bold** into HTML."""
    out = html.escape(text, quote=False)
    # The text is already escaped (& -> &amp;); only quotes are left to escape inside the attribute.
    out = _LINK.sub(lambda m: f'<a href="{m.group(2).replace(chr(34), "&quot;")}">{m.group(1)}</a>', out)
    return _BOLD.sub(r"<b>\1</b>", out)


def _entry_html(source: Entry, bullets: list[str], lang: str) -> str:
    parts = ['<div class="entry">',
             f'  <div class="row"><b>{inline(source.title.get(lang))}</b><span class="date">{inline(source.dates.get(lang))}</span></div>']
    if source.meta:
        parts.append(f'  <div class="meta">{inline(source.meta.get(lang))}</div>')
    if bullets:
        parts.append("  <ul>")
        parts += [f"    <li>{inline(b)}</li>" for b in bullets]
        parts.append("  </ul>")
    parts.append("</div>")
    return "\n".join(parts)


def _section(profile: Profile, entries: list[TailoredEntry], lang: str) -> str:
    blocks = []
    for e in entries:
        source = profile.entry(e.entry_id)
        if source is not None:
            blocks.append(_entry_html(source, [b.text for b in e.bullets], lang))
    return "\n".join(blocks)


def render_html(profile: Profile, cv: TailoredCV, lang: str, photo_uri: str | None) -> str:
    h = HEADINGS[lang]
    c = profile.contact
    contact_line1 = [inline(c.location.get(lang))]
    if c.phone:
        contact_line1.append(html.escape(c.phone))
    if c.email:
        contact_line1.append(f'<a href="mailto:{html.escape(c.email, quote=True)}">{html.escape(c.email)}</a>')
    links = [f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>' for label, url in c.links]
    contact = " • ".join(contact_line1)
    if links:
        contact += "<br>\n    " + " • ".join(links)
    if profile.status_line:
        contact += "<br>\n    " + inline(profile.status_line.get(lang))

    groups = {g.id: g for g in profile.skills}
    skill_lines = [
        f"  <p><b>{inline(groups[s.group_id].name.get(lang))}:</b> {inline(', '.join(s.items))}</p>"
        for s in cv.skills if s.group_id in groups and s.items
    ]
    if profile.footer:
        skill_lines.append(f"  <p>{inline(profile.footer.get(lang))}</p>")

    experience = f"<h2>{h['experience']}</h2>\n{_section(profile, cv.experience, lang)}"
    projects = f"<h2>{h['projects']}</h2>\n{_section(profile, cv.projects, lang)}" if cv.projects else ""
    middle = [projects, experience] if cv.sections_order == "projects_first" else [experience, projects]
    education = "\n".join(_entry_html(e, [b.get(lang) for b in e.bullets], lang) for e in profile.education)
    photo = f'  <img src="{html.escape(photo_uri, quote=True)}" alt="">\n' if photo_uri else ""

    return f"""<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<title>{html.escape(profile.name.title())} — CV</title>
<style>{CSS}</style>
</head>
<body>
<header{' class="with-photo"' if photo_uri else ''}>
{photo}  <h1>{html.escape(profile.name)}</h1>
  <div class="title">{inline(cv.headline)}</div>
  <div class="contact">
    {contact}
  </div>
</header>

<h2>{h['summary']}</h2>
<p>{inline(cv.summary)}</p>

{middle[0]}

{middle[1]}

<h2>{h['education']}</h2>
{education}

<h2>{h['skills']}</h2>
<div class="skills">
{chr(10).join(skill_lines)}
</div>
</body>
</html>
"""


# --- PDF -----------------------------------------------------------------------

BROWSER_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "msedge", "google-chrome", "chromium", "chromium-browser", "chrome",
]


class PdfError(RuntimeError):
    pass


def find_browser(configured: str | None = None) -> str:
    for candidate in ([configured] if configured and configured != "auto" else []) + BROWSER_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
        found = shutil.which(candidate)
        if found:
            return found
    raise PdfError("No Edge or Chrome found for PDF output; set tailoring.browser in config/settings.yaml")


def _wait_for_pdf(pdf_path: Path, timeout: float) -> int | None:
    """Edge's launcher can return before the PDF is written: wait until the file is complete."""
    deadline = time.monotonic() + timeout
    last_size = -1
    while time.monotonic() < deadline:
        if pdf_path.exists():
            size = pdf_path.stat().st_size
            if size > 0 and size == last_size:
                try:
                    return len(PdfReader(str(pdf_path)).pages)
                except Exception:  # still being written
                    pass
            last_size = size
        time.sleep(0.3)
    return None


def html_to_pdf(html_path: Path, pdf_path: Path, browser: str, timeout: float = 60.0) -> int:
    """Print with a headless browser (the same engine the original CVs were made with). Returns page count."""
    pdf_path.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="jobhunter-browser-", ignore_cleanup_errors=True) as profile_dir:
        # A separate profile so a running browser window doesn't swallow the job.
        cmd = [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--no-pdf-header-footer",
               f"--user-data-dir={profile_dir}", f"--print-to-pdf={pdf_path}", html_path.resolve().as_uri()]
        result = subprocess.run(cmd, capture_output=True, timeout=timeout)
        pages = _wait_for_pdf(pdf_path, timeout)
    if pages is None:
        raise PdfError(f"Browser did not write a PDF (exit {result.returncode}): {result.stderr[-500:]!r}")
    return pages


def trim_one_bullet(cv: TailoredCV) -> str | None:
    """Drop the least important bullet: the last bullet of the longest entry, projects first.

    Returns the dropped bullet's source id, or None when nothing more can go.
    """
    for entries in ((cv.projects, cv.experience) if cv.sections_order == "experience_first" else (cv.experience, cv.projects)):
        candidates = [e for e in entries if len(e.bullets) > 1]
        if candidates:
            longest = max(reversed(candidates), key=lambda e: len(e.bullets))
            return longest.bullets.pop().source_id
    if len(cv.projects) > 1:
        dropped = cv.projects.pop()
        return dropped.entry_id
    return None


def render_pdf(profile: Profile, cv: TailoredCV, lang: str, out_dir: Path, filename: str,
               photo: Path | None, browser: str, max_trims: int = 8) -> tuple[Path, list[str]]:
    """Write cv.html and <filename>.pdf, trimming bullets until the CV fits on one page."""
    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / "cv.html"
    pdf_path = out_dir / filename
    photo_uri = photo.resolve().as_uri() if photo and photo.exists() else None
    trimmed: list[str] = []
    for _ in range(max_trims + 1):
        html_path.write_text(render_html(profile, cv, lang, photo_uri), encoding="utf-8")
        pages = html_to_pdf(html_path, pdf_path, browser)
        if pages <= 1:
            return pdf_path, trimmed
        dropped = trim_one_bullet(cv)
        if dropped is None:
            break
        trimmed.append(dropped)
        log.info("CV is %d pages; dropped %s", pages, dropped)
    log.warning("CV still does not fit on one page after trimming")
    return pdf_path, trimmed
