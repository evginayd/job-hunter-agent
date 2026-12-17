"""Job-alert emails (LinkedIn, Kariyer.net, Indeed, Youthall...) read from Gmail.

Reading the alerts the sites already email you avoids scraping those sites.
Access is read-only (gmail.readonly). Every alert format differs, so a cheap
model extracts the postings; links are numbered ([L1], [L2]...) and the model
answers with link numbers, so URLs can never be garbled or invented.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parseaddr
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from jobhunter.llm import LLM
from jobhunter.models import ExtractedJobs, Job

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
MAX_EMAIL_CHARS = 40_000

EXTRACTION_SYSTEM = """You extract job postings from job-alert emails sent by job sites \
(LinkedIn, Kariyer.net, Indeed, Youthall, Coderspace and similar).

Rules:
- Set is_job_alert=false and return no jobs if the email is not a list of job postings \
(e.g. a message, a newsletter, a security notice, an application confirmation).
- Include only postings actually listed in the email. Never invent or infer postings.
- title, company and location must be copied as written in the email. Use "" for a missing location.
- link_id is the number N of the [LN] marker attached to that posting's title or "view job" link. \
Use null if no link clearly belongs to that posting.
- Ignore "similar jobs" ads for paid products, unsubscribe links and footer links."""


# --- auth ---------------------------------------------------------------------

def _paths(secrets_dir: Path) -> tuple[Path, Path]:
    return secrets_dir / "gmail_credentials.json", secrets_dir / "gmail_token.json"


def authorize(secrets_dir: Path) -> None:
    """One-time interactive OAuth (opens a browser). Stores a read-only token."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds_file, token_file = _paths(secrets_dir)
    if not creds_file.exists():
        raise FileNotFoundError(
            f"Put the OAuth client file downloaded from Google Cloud Console at {creds_file} (see README)."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(creds_file), SCOPES)
    creds = flow.run_local_server(port=0)
    secrets_dir.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json(), encoding="utf-8")


def load_credentials(secrets_dir: Path):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    from google.auth.exceptions import RefreshError

    _, token_file = _paths(secrets_dir)
    if not token_file.exists():
        return None
    creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if creds.valid:
        return creds
    if not creds.refresh_token:
        raise GmailAuthExpired("Gmail token has no refresh token")
    try:
        creds.refresh(Request())
    except RefreshError as exc:  # "invalid_grant": expired (7 days in Testing mode) or revoked
        raise GmailAuthExpired(str(exc)) from exc
    token_file.write_text(creds.to_json(), encoding="utf-8")
    return creds


class GmailAuthExpired(RuntimeError):
    """The saved Gmail permission no longer works; `jobhunter gmail-auth` renews it.

    Google expires the permission every 7 days while the OAuth app is in Testing mode."""


# --- email parsing ------------------------------------------------------------

@dataclass
class AlertEmail:
    message_id: str
    sender: str
    subject: str
    html: str
    text: str
    thread_id: str = ""
    received_at: str = ""  # ISO time Gmail received it (UTC)


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def _walk_parts(payload: dict) -> tuple[str, str]:
    html, text = "", ""
    stack = [payload]
    while stack:
        part = stack.pop()
        stack.extend(part.get("parts") or [])
        data = (part.get("body") or {}).get("data")
        if not data:
            continue
        mime = part.get("mimeType", "")
        if mime == "text/html" and not html:
            html = _decode(data)
        elif mime == "text/plain" and not text:
            text = _decode(data)
    return html, text


def parse_message(msg: dict) -> AlertEmail:
    headers = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
    html, text = _walk_parts(msg.get("payload", {}))
    received = ""
    if str(msg.get("internalDate", "")).isdigit():
        received = datetime.fromtimestamp(int(msg["internalDate"]) / 1000, tz=timezone.utc).isoformat(timespec="seconds")
    return AlertEmail(
        message_id=msg["id"],
        sender=headers.get("from", ""),
        subject=headers.get("subject", ""),
        html=html,
        text=text,
        thread_id=msg.get("threadId", ""),
        received_at=received,
    )


def html_with_links(html: str) -> tuple[str, dict[int, str]]:
    """Visible text where each link is tagged [L#], plus the {#: url} table."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    links: dict[int, str] = {}
    by_url: dict[str, int] = {}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href.startswith("http"):
            continue
        n = by_url.setdefault(href, len(by_url) + 1)
        links[n] = href
        label = a.get_text(" ", strip=True)
        a.replace_with(f"{label} [L{n}]" if label else f"[L{n}]")
    lines = (line.strip() for line in soup.get_text("\n").splitlines())
    return "\n".join(line for line in lines if line), links


_LINKEDIN_JOB = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(?:[^/?]*-)?(\d+)")


def canonical_url(url: str) -> str:
    """Drop tracking parameters; LinkedIn job links become linkedin.com/jobs/view/<id>/."""
    m = _LINKEDIN_JOB.search(url)
    if m:
        return f"https://www.linkedin.com/jobs/view/{m.group(1)}/"
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith(("utm_", "trk", "tracking"))]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def source_name(sender: str) -> str:
    """'LinkedIn <jobalerts-noreply@linkedin.com>' -> 'linkedin'."""
    domain = parseaddr(sender)[1].rsplit("@", 1)[-1].lower()
    labels = [p for p in domain.split(".") if p not in ("com", "net", "org", "io", "tr", "co", "mail", "e", "email", "news")]
    return labels[-1] if labels else domain or "email"


def extract_jobs(llm: LLM, model: str, email: AlertEmail) -> list[Job]:
    if email.html:
        body, links = html_with_links(email.html)
    else:
        body, links = email.text, {}
    if len(body) > MAX_EMAIL_CHARS:
        log.warning("Email %s is %d chars; only the first %d are read.", email.message_id, len(body), MAX_EMAIL_CHARS)
        body = body[:MAX_EMAIL_CHARS]

    result = llm.parse(
        purpose="extract_alert",
        model=model,
        system=EXTRACTION_SYSTEM,
        user=f"From: {email.sender}\nSubject: {email.subject}\n\n{body}",
        schema=ExtractedJobs,
    )
    if not result.is_job_alert:
        return []

    src = f"gmail:{source_name(email.sender)}"
    jobs = []
    for ej in result.jobs:
        raw_url = links.get(ej.link_id) if ej.link_id is not None else None
        if not raw_url or not ej.title or not ej.company:
            log.debug("Skipping posting without link/title/company: %s", ej)
            continue
        url = canonical_url(raw_url)
        m = _LINKEDIN_JOB.search(url)
        external_id = m.group(1) if m else hashlib.sha256(url.encode()).hexdigest()[:16]
        jobs.append(Job(source=src, external_id=external_id, title=ej.title.strip(),
                        company=ej.company.strip(), location=ej.location.strip(), url=url))
    return jobs


# --- fetch --------------------------------------------------------------------

def fetch_emails(secrets_dir: Path, query: str, max_messages: int, skip) -> list[AlertEmail] | None:
    """Emails matching a Gmail search, minus those `skip(message_id)` says were handled.

    Returns None if Gmail is not connected. Read-only."""
    creds = load_credentials(secrets_dir)
    if creds is None:
        return None
    from google.auth.exceptions import RefreshError
    from googleapiclient.discovery import build

    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    emails = []
    try:
        resp = service.users().messages().list(userId="me", q=query, maxResults=max_messages).execute()
        for ref in resp.get("messages", []):
            if skip(ref["id"]):
                continue
            msg = service.users().messages().get(userId="me", id=ref["id"], format="full").execute()
            emails.append(parse_message(msg))
    except RefreshError as exc:  # token expired between loading and use
        raise GmailAuthExpired(str(exc)) from exc
    return emails


def fetch_alert_emails(secrets_dir: Path, query: str, max_messages: int, already_processed) -> list[AlertEmail]:
    """Unprocessed alert emails matching `query`. Returns [] if Gmail is not set up."""
    emails = fetch_emails(secrets_dir, query, max_messages, already_processed)
    if emails is None:
        log.info("Gmail not connected (run `jobhunter gmail-auth`); skipping email alerts.")
        return []
    log.info("Gmail: %d new alert emails", len(emails))
    return emails
