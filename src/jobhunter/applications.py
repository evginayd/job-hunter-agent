"""After 👍: get the posting text if needed, tailor the CV + cover letter, deliver them to Telegram.

You still apply yourself; the ✅ button records that you did.
"""

from __future__ import annotations

import html
import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import anthropic

from jobhunter.config import Settings
from jobhunter.db import Database, now_iso, score_from_row
from jobhunter.llm import LLM, LLMError, LLMNotConfigured
from jobhunter.models import JobStatus
from jobhunter.profile import load_profile
from jobhunter.sources import linkedin
from jobhunter.render import PdfError, find_browser, render_pdf
from jobhunter.tailoring import TailorResult, choose_language, tailor
from jobhunter.telegram import Event, Telegram

log = logging.getLogger(__name__)

MIN_POSTING_CHARS = 200
LANGUAGE_TR = {"en": "İngilizce", "tr": "Türkçe"}

AWAITING = "awaiting_description"
READY = "ready"
FAILED = "failed"


def ascii_slug(text: str, sep: str = "_") -> str:
    text = text.replace("ı", "i").replace("İ", "I")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", sep, text).strip(sep)


def local_midnight_utc() -> str:
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).isoformat(timespec="seconds")


def result_buttons(job_id: int, url: str) -> list[list[dict[str, str]]]:
    return [
        [{"text": "✅ Başvurdum", "callback_data": f"applied:{job_id}"},
         {"text": "👎 Vazgeçtim", "callback_data": f"skip:{job_id}"}],
        [{"text": "🔁 Yeniden hazırla", "callback_data": f"redo:{job_id}"},
         {"text": "🔗 İlanı aç", "url": url}],
    ]


class ApplicationService:
    def __init__(self, settings: Settings, db: Database, llm: LLM, telegram: Telegram | None):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.telegram = telegram
        self.cfg = settings.section("tailoring")

    # --- messaging -----------------------------------------------------------
    def _say(self, text: str, buttons: list[list[dict[str, str]]] | None = None) -> dict | None:
        if self.telegram is None:
            print(re.sub(r"</?[a-z][^>]*>", "", text))
            return None
        try:
            return self.telegram.send(text, buttons)
        except Exception as exc:
            log.error("Telegram send failed: %s", exc)
            return None

    # --- events --------------------------------------------------------------
    def handle(self, events: list[Event]) -> None:
        for event in events:
            try:
                if event.kind == "text":
                    self.on_text(event.text, event.reply_to)
                elif event.action == "int":
                    self.on_interested(event.job_id)
                elif event.action in ("bare", "redo"):
                    self.prepare(event.job_id)
            except (anthropic.APIError, LLMNotConfigured) as exc:
                log.error("Claude API error, stopping event handling: %s", exc)
                self._say(f"⚠️ Claude API hatası, CV hazırlanamadı: {html.escape(str(exc))[:300]}")
                return

    def on_interested(self, job_id: int) -> None:
        row = self.db.get_job(job_id)
        if row is None or self.is_closed(row):
            return
        row = self.db.get_job(job_id)  # is_closed may have filled in the description
        if not (row["description"] or "").strip():
            self.ask_for_posting(job_id)
            return
        self.prepare(job_id, checked=True)

    def is_closed(self, row) -> bool:
        """Does the posting still take applications? If not: say so, record it, make nothing.

        LinkedIn postings are checked on their page right now (which also fills in a missing
        description); company-board jobs are closed when they left the board."""
        closed = bool(row["closed_at"])
        if not closed and linkedin.is_linkedin_job(row["source"], row["external_id"]):
            posting = linkedin.fetch_many([row["external_id"]]).get(row["external_id"])
            if posting is not None:
                closed = posting.closed
                if not closed and posting.text and not (row["description"] or "").strip():
                    self.db.set_description(row["id"], posting.text)
        if closed:
            self.db.mark_closed(row["id"])
            self.db.set_status(row["id"], JobStatus.SKIPPED, "no longer accepting applications")
            self.db.forget_unfinished_application(row["id"])
            e = html.escape
            self._say(f"🚫 <b>{e(row['title'])} — {e(row['company'])}</b> artık başvuru kabul etmiyor. "
                      "CV hazırlamadım.")
        return closed

    def ask_for_posting(self, job_id: int) -> None:
        row = self.db.get_job(job_id)
        e = html.escape
        msg = self._say(
            f"📋 <b>{e(row['title'])} — {e(row['company'])}</b>\n"
            "Bu ilanın sadece başlığı var. CV'yi ilana göre uyarlayabilmem için ilan metnini "
            f'<a href="{e(row["url"], quote=True)}">ilan sayfasından</a> kopyalayıp '
            "<b>bu mesajı yanıtlayarak</b> yapıştır.\n"
            "İstersen sadece başlığa göre de hazırlarım:",
            [[{"text": "▶️ Başlığa göre hazırla", "callback_data": f"bare:{job_id}"}]],
        )
        self.db.save_application(job_id, AWAITING)
        if msg and "message_id" in msg:
            self.db.set_meta(f"await_posting:{msg['message_id']}", str(job_id))

    def on_text(self, text: str, reply_to: int | None) -> None:
        job_id = None
        if reply_to is not None:
            value = self.db.get_meta(f"await_posting:{reply_to}")
            job_id = int(value) if value else None
        if job_id is None:
            waiting = self.db.applications_in_state(AWAITING)
            if len(waiting) == 1:
                job_id = waiting[0]["job_id"]
            else:
                self._say("Bu metnin hangi ilan için olduğunu anlayamadım. İlan metnini, ilgili "
                          "\"📋 ilan metnini yapıştır\" mesajına <b>yanıt</b> olarak gönder.")
                return
        app = self.db.get_application(job_id)
        if app is None or app["state"] != AWAITING:
            self._say("Bu ilan için CV zaten hazırlandı. Yeniden hazırlamak için 🔁 butonunu kullan.")
            return
        if len(text) < MIN_POSTING_CHARS:
            self._say(f"Bu metin çok kısa ({len(text)} karakter). İlan metninin tamamını yapıştırır mısın?")
            return
        self.db.set_description(job_id, text)
        self.prepare(job_id)

    # --- the work --------------------------------------------------------------
    def prepare_pending(self) -> None:
        """👍 jobs that were never tailored (e.g. the daily limit was hit, or no bot was running)."""
        for row in self.db.jobs_to_tailor():
            try:
                self.on_interested(row["id"])
            except (anthropic.APIError, LLMNotConfigured) as exc:
                log.error("Claude API error, stopping: %s", exc)
                return

    def under_daily_limit(self) -> bool:
        limit = int(self.cfg.get("max_per_day", 8))
        return self.db.tailored_since(local_midnight_utc()) < limit

    def prepare(self, job_id: int, checked: bool = False) -> Path | None:
        """Tailor, check, render and deliver. Returns the PDF path, or None if nothing was made.

        `checked`: the caller already made sure the posting is still open."""
        row = self.db.get_job(job_id)
        if row is None or (not checked and self.is_closed(row)):
            return None
        e = html.escape
        if not self.under_daily_limit():
            self._say(f"⏸ Bugünkü CV hazırlama sınırına ulaşıldı ({self.cfg.get('max_per_day', 8)}). "
                      f"<b>{e(row['title'])} — {e(row['company'])}</b> bir sonraki çalıştırmada hazırlanacak.")
            self.db.forget_unfinished_application(job_id)  # so the next run picks it up again
            return None

        self._say(f"⏳ CV ve ön yazı hazırlanıyor: <b>{e(row['title'])} — {e(row['company'])}</b>")
        started = now_iso()
        score = score_from_row(row)
        language = choose_language(score.posting_language if score else None, row["description"] or "")
        try:
            profile = load_profile(self.settings)
            result = tailor(
                self.llm, profile,
                title=row["title"], company=row["company"], location=row["location"] or "",
                description=row["description"] or "", language=language,
                model=self.cfg.get("model", "claude-sonnet-5-5"),
                effort=self.cfg.get("effort", "medium"),
                check_model=self.cfg.get("check_model", "claude-haiku-5-5"),
            )
            out_dir = self.settings.data_dir / "applications" / f"{job_id}-{ascii_slug(row['company'], '-')[:40]}"
            filename = f"{ascii_slug(profile.name.title())}_CV_{ascii_slug(row['company'])[:30]}.pdf"
            photo = self.settings.data_dir / profile.photo if profile.photo else None
            pdf, trimmed = render_pdf(profile, result.cv, language, out_dir, filename, photo,
                                      find_browser(self.cfg.get("browser")))
        except (LLMError, PdfError) as exc:
            log.error("Tailoring failed for job %s: %s", job_id, exc)
            self.db.save_application(job_id, FAILED, error=str(exc)[:500],
                                     cost_usd=self.db.usage_summary(since_iso=started)["total_cost_usd"])
            self._say(f"❌ CV hazırlanamadı: <b>{e(row['title'])}</b>\n{e(str(exc))[:300]}",
                      [[{"text": "🔁 Tekrar dene", "callback_data": f"redo:{job_id}"}]])
            return None

        self._save_files(out_dir, row, result, trimmed)
        cost = self.db.usage_summary(since_iso=started)["total_cost_usd"]
        self.db.save_application(
            job_id, READY, language=language, dir=str(out_dir), pdf_path=str(pdf), error=None, cost_usd=cost,
            issues_json=json.dumps([i.model_dump() for i in result.issues], ensure_ascii=False),
        )
        self.db.set_status(job_id, JobStatus.READY)
        self._deliver(row, result, pdf, trimmed, cost)
        return pdf

    def _save_files(self, out_dir: Path, row, result: TailorResult, trimmed: list[str]) -> None:
        (out_dir / "cover_letter.txt").write_text(result.cv.cover_letter.strip() + "\n", encoding="utf-8")
        (out_dir / "posting.txt").write_text(
            f"{row['title']}\n{row['company']} — {row['location']}\n{row['url']}\n\n{row['description']}\n", encoding="utf-8"
        )
        (out_dir / "tailored.json").write_text(json.dumps({
            "language": result.language,
            "cv": result.cv.model_dump(),
            "repaired": result.repaired,
            "unresolved_issues": [i.model_dump() for i in result.issues],
            "trimmed_to_fit": trimmed,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    def _deliver(self, row, result: TailorResult, pdf: Path, trimmed: list[str], cost: float) -> None:
        e = html.escape
        cv = result.cv
        caption = [f"📄 <b>{e(row['title'])} — {e(row['company'])}</b>",
                   f"Dil: {LANGUAGE_TR[result.language]} · maliyet ${cost:.3f}", "", e(cv.notes_tr)]
        if cv.gaps_tr:
            caption += ["", "<b>İlanda olup profilinde olmayanlar</b> (mülakata hazırlan):"]
            caption += [f"• {e(g.strip().rstrip('.'))}" for g in cv.gaps_tr[:6]]
        if result.issues:
            caption += ["", f"⚠️ <b>{len(result.issues)} kontrol uyarısı</b> var, aşağıda."]
        if self.telegram is None:
            print("\n".join(caption).replace("<b>", "").replace("</b>", ""))
            print(f"\nPDF: {pdf}\nÖn yazı: {pdf.parent / 'cover_letter.txt'}")
            for issue in result.issues:
                print(f"  ⚠️ {issue.where}: {issue.claim} — {issue.problem}")
            return
        try:
            self.telegram.send_document(pdf, "\n".join(caption))
            if result.issues:
                lines = ["⚠️ <b>Göndermeden önce kontrol et</b> (profilinde dayanağı bulunamayan ifadeler):"]
                lines += [f"• <i>{e(i.where)}</i>: “{e(i.claim)}” — {e(i.problem)}" for i in result.issues[:8]]
                self.telegram.send("\n".join(lines))
            self.telegram.send(
                "✉️ <b>Ön yazı</b> (kopyalayıp kullanabilirsin):\n\n" + e(cv.cover_letter.strip()),
                result_buttons(row["id"], row["url"]),
            )
        except Exception as exc:
            log.error("Could not deliver documents to Telegram: %s", exc)
            self._say(f"⚠️ Belgeler hazır ama gönderilemedi: {e(str(exc))[:200]}\nKlasör: {e(str(pdf.parent))}")
