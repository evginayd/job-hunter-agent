"""The daily run: collect -> de-duplicate -> pre-filter -> score -> digest."""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import anthropic
import httpx

from jobhunter.applications import ApplicationService
from jobhunter.config import Settings
from jobhunter.db import Database, now_iso, score_from_row
from jobhunter.filters import prefilter
from jobhunter.llm import LLM, LLMError, LLMNotConfigured
from jobhunter.models import Job, JobStatus
from jobhunter.profile import load_profile, render_profile
from jobhunter.scoring import build_system_prompt, score_job
from jobhunter.sources import ats, gmail_alerts, linkedin
from jobhunter.text import contains_term, normalize
from jobhunter.telegram import Telegram, format_job, handle_updates, send_digest
from jobhunter.tracking import ReplyTracker

log = logging.getLogger(__name__)


def is_title_only(row) -> bool:
    score = score_from_row(row)
    return score is not None and score.info_level.value == "title_only"


@dataclass
class RunReport:
    collected: int = 0
    new: int = 0
    filtered_out: int = 0
    candidates: int = 0
    scored: int = 0
    digest_sent: int = 0
    decisions_recorded: int = 0
    replies: int = 0
    alerts_sent: int = 0
    errors: list[str] = field(default_factory=list)
    cost_usd: float = 0.0

    def summary(self) -> str:
        lines = [
            f"Toplanan ilan: {self.collected} (yeni: {self.new})",
            f"Ön filtrede elenen: {self.filtered_out} · puanlanan: {self.scored}",
            f"Özete giren: {self.digest_sent} · kaydedilen karar: {self.decisions_recorded}",
            f"Başvurularla ilgili yeni mail: {self.replies}",
            f"Bu çalıştırmanın API maliyeti: ${self.cost_usd:.4f}",
        ]
        if self.errors:
            lines.append("Hatalar: " + "; ".join(self.errors))
        return "\n".join(lines)


class Pipeline:
    def __init__(self, settings: Settings, db: Database, llm: LLM | None = None, telegram: Telegram | None = None):
        self.settings = settings
        self.db = db
        self.llm = llm or LLM(db)
        self.telegram = telegram
        self.report = RunReport()
        self.applications = ApplicationService(settings, db, self.llm, telegram)
        self.tracker = ReplyTracker(settings, db, self.llm, telegram)

    # --- steps -------------------------------------------------------------
    def _store(self, jobs: list[Job]) -> None:
        for job in jobs:
            _, is_new = self.db.upsert_job(job)
            self.report.collected += 1
            self.report.new += int(is_new)

    def collect_ats(self) -> None:
        jobs, errors = ats.fetch_all(self.settings.companies)
        self._store(jobs)
        by_source: dict[str, set[str]] = {}
        for job in jobs:
            by_source.setdefault(job.source, set()).add(job.fingerprint)
        closed = sum(self.db.close_missing(source, seen) for source, seen in by_source.items())
        if closed:
            log.info("%d job(s) left their company's board: marked closed", closed)
        self.report.errors += [f"{name}: {err}" for name, err in errors.items()]

    def collect_gmail(self) -> None:
        cfg = self.settings.section("gmail")
        model = self.settings.section("extraction").get("model", "claude-haiku-5-5")
        try:
            emails = gmail_alerts.fetch_alert_emails(
                self.settings.secrets_dir, cfg.get("query", ""), int(cfg.get("max_messages", 40)), self.db.email_processed
            )
        except gmail_alerts.GmailAuthExpired as exc:
            self.gmail_expired(exc)
            return
        except Exception as exc:
            log.warning("Gmail fetch failed: %s", exc)
            self.report.errors.append(f"gmail: {exc}")
            return
        for email in emails:
            try:
                jobs = gmail_alerts.extract_jobs(self.llm, model, email)
            except LLMError as exc:  # permanent for this email: don't retry forever
                log.warning("Extraction failed for %s: %s", email.subject, exc)
                self.db.mark_email_processed(email.message_id, 0)
                continue
            except (anthropic.APIError, LLMNotConfigured) as exc:  # auth/network: leave unprocessed, retry next run
                self.report.errors.append(f"extraction: {exc}")
                log.error("Claude API error during extraction, stopping: %s", exc)
                return
            self._store(jobs)
            self.db.mark_email_processed(email.message_id, len(jobs))
            log.info("  %-45.45s -> %d jobs", email.subject, len(jobs))

    def gmail_expired(self, exc: Exception) -> None:
        log.error("Gmail permission expired: %s", exc)
        if "gmail: izin süresi doldu" not in self.report.errors:
            self.report.errors.append("gmail: izin süresi doldu")
        today = datetime.now().date().isoformat()
        if self.db.get_meta("gmail_expired_alerted") == today:  # once a day is enough
            return
        self.db.set_meta("gmail_expired_alerted", today)
        self.alert(
            "⚠️ <b>Gmail izni süresi doldu</b>\n"
            "İş alarmları ve şirketlerden gelen cevaplar okunamıyor. Yenilemek için proje klasöründe çalıştır:\n"
            "<code>.venv\\Scripts\\python -m jobhunter gmail-auth</code>"
        )

    def track_replies(self) -> None:
        """Company emails about your applications -> status updates + Telegram messages."""
        try:
            self.report.replies += len(self.tracker.run())
        except gmail_alerts.GmailAuthExpired as exc:
            self.gmail_expired(exc)
        except (anthropic.APIError, LLMNotConfigured) as exc:  # emails stay unprocessed, retried next time
            self.report.errors.append(f"tracking: {exc}")
            log.error("Claude API error during reply tracking, stopping: %s", exc)
        except Exception as exc:
            log.warning("Reply tracking failed: %s", exc)
            self.report.errors.append(f"tracking: {exc}")

    def prefilter_new(self) -> None:
        cfg = self.settings.section("prefilter")
        for row in self.db.jobs_with_status(JobStatus.NEW):
            keep, reason = prefilter(row["title"], row["location"], cfg)
            if keep:
                self.db.set_status(row["id"], JobStatus.CANDIDATE)
                self.report.candidates += 1
            else:
                self.db.set_status(row["id"], JobStatus.FILTERED_OUT, reason)
                self.report.filtered_out += 1

    def enrich_candidates(self) -> None:
        self.enrich_linkedin()
        rows = [r for r in self.db.jobs_with_status(JobStatus.CANDIDATE) if r["detail_url"] and not r["description"]]
        if not rows:
            return
        with httpx.Client(timeout=ats.TIMEOUT, headers=ats.HEADERS) as client:
            for row in rows:
                try:
                    self.db.set_description(row["id"], ats.enrich_job(client, row["detail_url"]))
                except Exception as exc:
                    log.warning("Could not fetch details for %s: %s", row["title"], exc)

    def enrich_linkedin(self) -> None:
        """LinkedIn alerts carry only a title: read each posting's public page before scoring."""
        cfg = self.settings.section("linkedin")
        if not cfg.get("read_descriptions", True):
            return
        rows = [r for r in self.db.jobs_with_status(JobStatus.CANDIDATE)
                if not r["description"] and linkedin.is_linkedin_job(r["source"], r["external_id"])]
        rows = rows[: int(cfg.get("max_per_run", 40))]
        if not rows:
            return
        log.info("Reading %d LinkedIn posting(s)...", len(rows))
        found = linkedin.fetch_many([r["external_id"] for r in rows])
        for row in rows:
            posting = found.get(row["external_id"])
            if posting is None:
                continue
            if posting.closed:  # no point scoring it
                self.db.mark_closed(row["id"])
                self.db.set_status(row["id"], JobStatus.FILTERED_OUT, "no longer accepting applications")
            elif posting.text:
                self.db.set_description(row["id"], posting.text)

    def drop_closed(self, rows: list, limit: int) -> list:
        """The first `limit` rows still open. LinkedIn jobs scored over 12 hours ago are checked again."""
        stale_before = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat(timespec="seconds")
        check = [r for r in rows[: limit * 2] if linkedin.is_linkedin_job(r["source"], r["external_id"])
                 and (r["scored_at"] or "") < stale_before]
        found = linkedin.fetch_many([r["external_id"] for r in check]) if check else {}
        open_rows = []
        for row in rows:
            posting = found.get(row["external_id"]) if linkedin.is_linkedin_job(row["source"], row["external_id"]) else None
            if posting is not None and posting.closed:
                self.db.mark_closed(row["id"])
                continue
            open_rows.append(row)
        return open_rows[:limit]

    def score_candidates(self) -> None:
        cfg = self.settings.section("scoring")
        model = cfg.get("model", "claude-haiku-5-5")
        limit = int(cfg.get("max_jobs_per_run", 60))
        effort = cfg.get("effort", "medium")
        rows = self.db.jobs_with_status(JobStatus.CANDIDATE, limit=limit)
        if not rows:
            return
        system_prompt = build_system_prompt(render_profile(load_profile(self.settings)))
        for row in rows:
            try:
                score = score_job(
                    self.llm, model, system_prompt, row["title"], row["company"], row["location"], row["description"], effort
                )
            except LLMError as exc:
                log.warning("Scoring failed for %s: %s", row["title"], exc)
                self.db.set_status(row["id"], JobStatus.FILTERED_OUT, f"scoring failed: {exc}")
                continue
            except (anthropic.APIError, LLMNotConfigured) as exc:
                self.report.errors.append(f"scoring: {exc}")
                log.error("Claude API error during scoring, stopping: %s", exc)
                return
            self.db.save_score(row["id"], score)
            self.report.scored += 1
            log.info("  %3d  %-50.50s %s", score.score, row["title"], row["company"])

    def digest(self) -> None:
        cfg = self.settings.section("digest")
        min_score = int(cfg.get("min_score", 60))
        min_title_only = int(cfg.get("min_score_title_only", min_score))
        max_items = int(cfg.get("max_items", 10))
        rows = self.db.digest_candidates(min_score, max_items * 5, min_title_only)
        # A title alone can't show the experience asked for; only clearly junior titles make it.
        junior_words = cfg.get("title_only_needs", [])
        rows = [r for r in rows if not is_title_only(r) or any(contains_term(normalize(r["title"]), w) for w in junior_words)]
        rows = self.drop_closed(rows, max_items)
        if not rows:
            log.info("No new jobs above the threshold for the digest.")
            return
        if self.telegram is None:
            print("\n=== Özet (Telegram ayarlı değil, sadece ekrana yazılıyor) ===\n")
            for row in rows:
                print(format_job(row).replace("<b>", "").replace("</b>", ""), "\n")
            return
        header = f"☀️ <b>Günlük iş özeti</b>\n{len(rows)} uygun ilan (eşik: {cfg.get('min_score', 60)})"
        sent = send_digest(self.telegram, rows, header)
        self.db.mark_notified(sent)
        self.report.digest_sent = len(sent)

    def alert(self, html_text: str) -> None:
        """Something needs the user's hands. Telegram if configured, the log otherwise."""
        if self.telegram is None:
            log.warning("ALERT: %s", html_text)
            return
        try:
            self.telegram.send(html_text)
            self.report.alerts_sent += 1
        except Exception as exc:
            log.error("Could not send alert to Telegram: %s", exc)

    def sync_decisions(self, timeout: int = 0) -> int:
        """Record your Telegram decisions and act on them (👍 -> tailored CV).

        Returns the number of events handled, or -1 if Telegram could not be reached."""
        if self.telegram is None:
            return 0
        try:
            events = handle_updates(self.telegram, self.db, timeout=timeout)
        except Exception as exc:
            log.warning("Could not read Telegram decisions: %s", exc)
            return -1
        self.report.decisions_recorded += sum(1 for e in events if e.kind == "button")
        self.applications.handle(events)
        for event in events:
            if event.kind == "command" and event.text in ("/basvurular", "/durum"):
                self.alert(self.tracker.status_report())
            elif event.kind == "command" and event.text == "/start":
                self.alert("Merhaba! Günlük iş özetini ve başvuru güncellemelerini buradan göndereceğim. "
                           "Başvurularının durumunu görmek için /basvurular yaz.")
        return len(events)

    def quiet_day_note(self) -> None:
        """A short message when the run had nothing to send, so silence never means 'did it run?'."""
        r = self.report
        if self.telegram is None or r.digest_sent or r.replies or r.alerts_sent:
            return
        lines = [
            "☀️ <b>Günlük kontrol tamam</b>",
            f"Bugün özete girecek yeni ilan yok (toplanan: {r.collected}, yeni: {r.new}, puanlanan: {r.scored}).",
            "Şirketlerden yeni cevap yok.",
        ]
        if r.errors:
            lines.append("⚠️ Bazı kaynaklar okunamadı: " + html.escape("; ".join(r.errors))[:300])
        self.alert("\n".join(lines))

    # --- full run ----------------------------------------------------------
    def run(self, use_ats: bool = True, use_gmail: bool = True, notify: bool = True) -> RunReport:
        started = now_iso()
        self.sync_decisions()
        if self.telegram is not None:
            self.applications.prepare_pending()
        if use_ats:
            log.info("Collecting from %d company boards...", len(self.settings.companies))
            self.collect_ats()
        if use_gmail:
            log.info("Collecting from Gmail job alerts...")
            self.collect_gmail()
            if self.settings.section("tracking").get("enabled", True):
                log.info("Checking Gmail for replies about your applications...")
                self.track_replies()
        self.prefilter_new()
        self.enrich_candidates()
        log.info("Scoring candidates...")
        self.score_candidates()
        if notify:
            self.digest()
            self.quiet_day_note()
        self.report.cost_usd = self.db.usage_summary(since_iso=started)["total_cost_usd"]
        return self.report
