"""Reply tracking: read company emails in Gmail, move each application along, tell you on Telegram.

Read-only, like the alert reader. Only emails that look like hiring mail (a company you
applied to, or words such as "başvuru", "interview", "assessment") are sent to the model;
the rest of your inbox is never sent anywhere. Nothing is ever sent from your mailbox.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

from jobhunter.config import Settings
from jobhunter.db import Database
from jobhunter.llm import LLM, LLMError
from jobhunter.models import Job, JobStatus, normalize_company
from jobhunter.sources import gmail_alerts
from jobhunter.text import contains_term, html_to_text, normalize

log = logging.getLogger(__name__)

MAX_BODY_CHARS = 6000
DEFAULT_QUERY = "newer_than:14d -from:me -category:promotions -from:jobalerts-noreply@linkedin.com"

Kind = Literal["confirmation", "viewed", "assessment", "interview", "offer", "rejection",
               "info_request", "outreach", "other"]

# Word stems (on Turkish-folded, lowercased text) that make an email worth a look.
_HIRING_WORDS = re.compile(
    r"(?<![a-z0-9])(basvur|mulakat|gorusme|interview|applica|applied|candida|aday|recruit|ise alim|"
    r"insan kaynak|talent|hiring|position|pozisyon|teklif|offer|assessment|case study|hackerrank|"
    r"codility|coderbyte|testgorilla|maalesef|unfortunately)"
)

# Where an application stands. Higher wins; a later email never moves it back.
STAGE = {JobStatus.APPLIED: 1, JobStatus.ASSESSMENT: 2, JobStatus.INTERVIEW: 3, JobStatus.OFFER: 4, JobStatus.REJECTED: 5}
KIND_STATUS: dict[str, JobStatus | None] = {
    "confirmation": JobStatus.APPLIED,
    "viewed": JobStatus.APPLIED,
    "assessment": JobStatus.ASSESSMENT,
    "interview": JobStatus.INTERVIEW,
    "offer": JobStatus.OFFER,
    "rejection": JobStatus.REJECTED,
    "info_request": JobStatus.APPLIED,
    "other": JobStatus.APPLIED,
    "outreach": None,  # a recruiter writing first: no application yet
}
KIND_TR = {
    "confirmation": "📨 Başvurun alındı",
    "viewed": "👀 Başvurun görüntülendi",
    "assessment": "📝 Test / ödev",
    "interview": "🗓 Mülakat daveti",
    "offer": "🎉 Teklif",
    "rejection": "❌ Olumsuz dönüş",
    "info_request": "📎 Senden bilgi/belge isteniyor",
    "outreach": "🤝 İşe alımcı sana yazdı",
    "other": "✉️ Başvuruyla ilgili mail",
}
# Sent one by one, right away. The rest are batched into one quiet message.
IMPORTANT = {"assessment", "interview", "offer", "rejection", "info_request", "outreach"}

STATUS_TR = {
    JobStatus.READY: "📄 CV hazır, başvurmadın",
    JobStatus.APPLIED: "✅ Başvuruldu",
    JobStatus.ASSESSMENT: "📝 Test / ödev",
    JobStatus.INTERVIEW: "🗓 Mülakat",
    JobStatus.OFFER: "🎉 Teklif",
    JobStatus.REJECTED: "❌ Olumsuz",
}
TRACKED = [JobStatus.INTERESTED, JobStatus.READY, *STAGE]

CLASSIFY_SYSTEM = """You read one email from a job seeker's inbox and decide whether it is about \
a job application or hiring process they are part of.

related=true only for: an application confirmation, "your application was viewed", a rejection, \
an invitation to a test / assessment / case study, interview scheduling or an interview invitation, \
a job offer, a request for information or documents about an application, or a recruiter writing \
to them personally about a role (outreach).
related=false for: job alerts and "jobs you may like" lists, newsletters, marketing, course or \
event ads, social notifications, account/security notices, and anything else.

kind: one of confirmation, viewed, assessment, interview, offer, rejection, info_request, \
outreach, other (related, but none of the above). For related=false use "other".
company: the hiring company as written (not the job site that relayed the email), "" if unknown.
job_title: the position as written, "" if not stated.
job_ref: the number N of the [JN] entry in the candidate's application list that this email is \
about, only when the company clearly matches (and the title too, if the list has several roles \
at that company). null if none matches.
summary_tr: one short Turkish sentence saying what the email says.
action_tr: in Turkish, what the candidate has to do and by when (e.g. "Cuma'ya kadar HackerRank \
testini çöz", "Görüşme için uygun saatlerini yanıtla"). "" if nothing is needed.
deadline: the date anything must be done by, as YYYY-MM-DD, worked out from the email's date when \
it says "within 3 days" or "Friday". null if no date is given.
Never invent details that are not in the email."""


class EmailClassification(BaseModel):
    related: bool
    kind: Kind
    company: str
    job_title: str
    job_ref: int | None = Field(description="N of the matching [JN] application, or null")
    summary_tr: str
    action_tr: str
    deadline: str | None = Field(description="YYYY-MM-DD or null")


@dataclass
class TrackedReply:
    kind: str
    job_id: int | None
    title: str
    company: str
    summary_tr: str
    action_tr: str
    deadline: str | None
    thread_id: str
    old_status: str | None
    new_status: str | None


def body_text(email: gmail_alerts.AlertEmail) -> str:
    text = email.text.strip() or html_to_text(email.html)
    return text[:MAX_BODY_CHARS]


def looks_like_hiring(email: gmail_alerts.AlertEmail, companies: list[str]) -> bool:
    """Cheap local check before anything leaves the machine."""
    hay = normalize(f"{email.sender}\n{email.subject}\n{body_text(email)[:3000]}")
    if _HIRING_WORDS.search(hay):
        return True
    return any(c and contains_term(hay, c) for c in companies)


def gmail_link(thread_id: str) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{thread_id}"


def format_date_tr(iso_date: str | None) -> str:
    if not iso_date or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso_date):
        return ""
    y, m, d = iso_date.split("-")
    return f"{d}.{m}.{y}"


def next_status(current: str, kind: str) -> JobStatus | None:
    """The status an email moves a job to, or None to leave it."""
    target = KIND_STATUS.get(kind)
    if target is None:
        return None
    try:
        now = JobStatus(current)
    except ValueError:
        now = None
    current_stage = STAGE.get(now, 0)
    if now == JobStatus.OFFER and target == JobStatus.REJECTED:
        return None  # an offer stays an offer
    return target if STAGE[target] > current_stage else None


class ReplyTracker:
    def __init__(self, settings: Settings, db: Database, llm: LLM, telegram=None):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.telegram = telegram
        self.cfg = settings.section("tracking")

    # --- the run -------------------------------------------------------------
    def run(self) -> list[TrackedReply]:
        """Check new emails, update applications, notify. Raises GmailAuthExpired."""
        emails = gmail_alerts.fetch_emails(
            self.settings.secrets_dir,
            self.cfg.get("query", DEFAULT_QUERY),
            int(self.cfg.get("max_messages", 100)),
            lambda mid: self.db.email_tracked(mid) or self.db.was_job_alert(mid),
        )
        if emails is None:
            log.info("Gmail not connected; skipping reply tracking.")
            return []
        return self.run_on(emails)

    def run_on(self, emails: list[gmail_alerts.AlertEmail]) -> list[TrackedReply]:
        replies = []
        for email in sorted(emails, key=lambda e: e.received_at):
            reply = self.process(email)
            if reply:
                replies.append(reply)
        log.info("Reply tracking: %d new emails, %d about applications", len(emails), len(replies))
        self.notify(replies)
        return replies

    def process(self, email: gmail_alerts.AlertEmail) -> TrackedReply | None:
        tracked = self.db.jobs_in_statuses(TRACKED, limit=80)
        if not looks_like_hiring(email, [normalize_company(r["company"]) for r in tracked]):
            self.db.save_email_event(email.message_id, False, thread_id=email.thread_id, received_at=email.received_at)
            return None
        try:
            c = self.classify(email, tracked)
        except LLMError as exc:  # permanent for this email
            log.warning("Could not classify %s: %s", email.subject, exc)
            self.db.save_email_event(email.message_id, False, thread_id=email.thread_id, received_at=email.received_at)
            return None
        if not c.related:
            self.db.save_email_event(email.message_id, False, thread_id=email.thread_id, received_at=email.received_at)
            return None

        job = self.match(c, tracked)
        if job is None and c.kind != "outreach" and (c.company.strip() or c.job_title.strip()):
            job = self.create_job(c, email)
        old = job["status"] if job else None
        new = next_status(old, c.kind) if job else None
        if job and new:
            self.db.set_status(job["id"], new, at=email.received_at or None)
        deadline = c.deadline if format_date_tr(c.deadline) else None
        self.db.save_email_event(
            email.message_id, True, thread_id=email.thread_id, received_at=email.received_at, kind=c.kind,
            job_id=job["id"] if job else None, sender=email.sender, subject=email.subject,
            summary_tr=c.summary_tr, action_tr=c.action_tr, deadline=deadline,
        )
        return TrackedReply(
            kind=c.kind, job_id=job["id"] if job else None,
            title=job["title"] if job else c.job_title, company=job["company"] if job else c.company,
            summary_tr=c.summary_tr, action_tr=c.action_tr, deadline=deadline, thread_id=email.thread_id,
            old_status=old, new_status=new.value if new else None,
        )

    def classify(self, email: gmail_alerts.AlertEmail, tracked) -> EmailClassification:
        listing = "\n".join(f"[J{r['id']}] {r['title']} — {r['company']}" for r in tracked) or "(none yet)"
        today = datetime.now(timezone.utc).date().isoformat()
        user = (
            f"Today's date: {today}\n\nThe candidate's applications:\n{listing}\n\n"
            f"--- email ---\nReceived: {email.received_at}\nFrom: {email.sender}\nSubject: {email.subject}\n\n"
            f"{body_text(email)}"
        )
        return self.llm.parse(
            purpose="track_reply", model=self.cfg.get("model", "claude-haiku-5-5"), system=CLASSIFY_SYSTEM,
            user=user, schema=EmailClassification, max_tokens=2000, effort=self.cfg.get("effort", "medium"),
        )

    def match(self, c: EmailClassification, tracked):
        by_id = {r["id"]: r for r in tracked}
        if c.job_ref in by_id:
            return by_id[c.job_ref]
        if not c.company.strip():
            return None
        if c.job_title.strip():  # the same posting seen in an alert or digest, never 👍'd here
            fp = Job(source="", external_id="", title=c.job_title, company=c.company, url="").fingerprint
            row = self.db.find_job(fp)
            if row is not None:
                return row
        company = normalize_company(c.company)
        same_company = [r for r in tracked if normalize_company(r["company"]) == company]
        return same_company[0] if len(same_company) == 1 else None

    def create_job(self, c: EmailClassification, email: gmail_alerts.AlertEmail):
        """An application made outside this tool (e.g. LinkedIn Easy Apply): track it from now on."""
        # No company named (e.g. a program announced through Coderspace): label it with the site.
        company = c.company.strip() or gmail_alerts.source_name(email.sender).title()
        job = Job(source="gmail:reply", external_id=email.message_id, title=c.job_title.strip() or "Başvuru",
                  company=company, url=gmail_link(email.thread_id))
        job_id, _ = self.db.upsert_job(job)  # status "new"; process() moves it to the email's stage
        return self.db.get_job(job_id)

    # --- telling you -----------------------------------------------------------
    def notify(self, replies: list[TrackedReply]) -> None:
        important = [r for r in replies if r.kind in IMPORTANT]
        quiet = [r for r in replies if r.kind not in IMPORTANT]
        for r in important:
            self._send(format_reply(r), [[{"text": "📧 Maili aç", "url": gmail_link(r.thread_id)}]])
        if quiet:
            e = html.escape
            lines = ["📬 <b>Başvuru güncellemeleri</b>"]
            lines += [f"• {KIND_TR[r.kind]}: " + " — ".join(e(x) for x in (r.title, r.company) if x) for r in quiet]
            self._send("\n".join(lines))

    def _send(self, text: str, buttons=None) -> None:
        if self.telegram is None:
            print(re.sub(r"</?[a-z][^>]*>", "", text), "\n")
            return
        try:
            self.telegram.send(text, buttons)
        except Exception as exc:
            log.error("Telegram send failed: %s", exc)

    # --- status report -----------------------------------------------------------
    def status_report(self) -> str:
        """All applications by stage, for /basvurular and `jobhunter applications`."""
        e = html.escape
        rows = self.db.jobs_in_statuses([JobStatus.READY, *STAGE], limit=300)
        if not rows:
            return "Henüz takip edilen başvuru yok. 👍 verdiğin ilanlar ve gelen kutundaki başvuru mailleri burada görünecek."
        now = datetime.now(timezone.utc)
        order = [JobStatus.OFFER, JobStatus.INTERVIEW, JobStatus.ASSESSMENT, JobStatus.APPLIED, JobStatus.READY, JobStatus.REJECTED]
        lines = [f"📋 <b>Başvurular</b> ({sum(r['status'] != JobStatus.REJECTED.value for r in rows)} aktif)"]
        for status in order:
            group = [r for r in rows if r["status"] == status.value]
            if not group:
                continue
            lines += ["", f"<b>{STATUS_TR[status]}</b> ({len(group)})"]
            limit = 5 if status == JobStatus.REJECTED else 15
            for r in group[:limit]:
                line = f"• {e(r['title'])} — {e(r['company'])}"
                event = self.db.last_email_event(r["id"])
                if event and event["deadline"] and status in (JobStatus.ASSESSMENT, JobStatus.INTERVIEW, JobStatus.APPLIED):
                    line += f" · ⏰ {format_date_tr(event['deadline'])}"
                if status == JobStatus.APPLIED and r["decided_at"]:
                    days = (now - datetime.fromisoformat(r["decided_at"])).days
                    if days >= 14 and (event is None or event["kind"] in ("confirmation", "viewed")):
                        line += f" · {days} gündür ses yok"
                lines.append(line)
            if len(group) > limit:
                lines.append(f"  … ve {len(group) - limit} tane daha")
        return "\n".join(lines)


def format_reply(r: TrackedReply) -> str:
    e = html.escape
    lines = [f"{KIND_TR[r.kind]} · <b>{e(r.company or '?')}</b>"]
    if r.title:
        lines.append(e(r.title))
    lines.append(e(r.summary_tr))
    if r.action_tr:
        lines.append(f"👉 <b>Yapman gereken:</b> {e(r.action_tr)}")
    if r.deadline:
        lines.append(f"⏰ Son tarih: {format_date_tr(r.deadline)}")
    if r.new_status:
        lines.append(f"Durum: {STATUS_TR[JobStatus(r.new_status)]}")
    if r.job_id is None and r.kind == "outreach":
        lines.append("<i>Takip listene eklenmedi; başvurursan bir sonraki mailde eklenir.</i>")
    return "\n".join(lines)
