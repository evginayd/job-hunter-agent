"""Telegram: daily digest with per-job buttons, and a poller that records your decisions."""

from __future__ import annotations

import html
import json
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from jobhunter.db import Database, score_from_row
from jobhunter.models import JobStatus

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{method}"

LOCATION_TR = {"istanbul": "İstanbul", "turkey_other": "Türkiye", "remote": "Uzaktan", "abroad": "Yurt dışı", "unknown": "?"}
# Button action -> the job status it records (None: an action the pipeline carries out).
ACTIONS: dict[str, JobStatus | None] = {
    "int": JobStatus.INTERESTED,
    "skip": JobStatus.SKIPPED,
    "applied": JobStatus.APPLIED,
    "bare": None,  # tailor a title-only job without its posting text
    "redo": None,  # tailor again
}
ACK = {
    "int": "👍 İlgileniyorum olarak kaydedildi",
    "skip": "👎 Geçildi",
    "applied": "✅ Başvuruldu olarak kaydedildi",
    "bare": "⏳ Başlıkla hazırlanıyor",
    "redo": "🔁 Yeniden hazırlanıyor",
}
LATER_STAGES = {JobStatus.ASSESSMENT.value, JobStatus.INTERVIEW.value, JobStatus.OFFER.value, JobStatus.REJECTED.value}
# Shown in Telegram's "/" menu.
BOT_COMMANDS = [{"command": "basvurular", "description": "Başvurularının durumu"}]
CAPTION_LIMIT = 1024
MESSAGE_LIMIT = 4096


@dataclass
class Event:
    """Something you did in Telegram: pressed a button, or sent text (e.g. a pasted posting)."""

    kind: str  # "button" | "text" | "command" (e.g. /basvurular)
    action: str = ""
    job_id: int = 0
    text: str = ""
    reply_to: int | None = None


class Telegram:
    def __init__(self, token: str, chat_id: str | None, client: httpx.Client | None = None):
        self.token = token
        self.chat_id = chat_id
        self.http = client or httpx.Client(timeout=httpx.Timeout(40.0))

    def call(self, method: str, **params: Any) -> Any:
        resp = self.http.post(API.format(token=self.token, method=method), json=params)
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
        return data["result"]

    def send(self, text: str, buttons: list[list[dict[str, str]]] | None = None) -> Any:
        params: dict[str, Any] = {
            "chat_id": self.chat_id, "text": text[:MESSAGE_LIMIT], "parse_mode": "HTML", "disable_web_page_preview": True,
        }
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        return self.call("sendMessage", **params)

    def send_document(self, path: Path, caption: str = "", buttons: list[list[dict[str, str]]] | None = None) -> Any:
        data: dict[str, Any] = {"chat_id": self.chat_id, "caption": caption[:CAPTION_LIMIT], "parse_mode": "HTML"}
        if buttons:
            data["reply_markup"] = json.dumps({"inline_keyboard": buttons})
        with path.open("rb") as f:
            resp = self.http.post(API.format(token=self.token, method="sendDocument"), data=data,
                                  files={"document": (path.name, f, "application/pdf")})
        result = resp.json()
        if not result.get("ok"):
            raise RuntimeError(f"Telegram sendDocument failed: {result.get('description')}")
        return result["result"]


def format_job(row: sqlite3.Row) -> str:
    s = score_from_row(row)
    e = html.escape
    lines = [f"<b>{row['score']}</b> · <b>{e(row['title'])}</b>", f"{e(row['company'])} — {e(row['location'] or 'konum yok')}"]
    if s:
        tags = [LOCATION_TR.get(s.location_fit.value, ""), s.role_category.value]
        if s.info_level.value == "title_only":
            tags.append("sadece başlık")
        lines.append(" · ".join(t for t in tags if t))
        lines.append(e(s.summary_tr))
        if s.missing_skills:
            lines.append("Eksik: " + e(", ".join(s.missing_skills[:5])))
        if s.red_flags:
            lines.append("⚠️ " + e(", ".join(s.red_flags[:3])))
    lines.append(f'<a href="{e(row["url"], quote=True)}">İlanı aç</a>')
    return "\n".join(lines)


def job_buttons(job_id: int) -> list[list[dict[str, str]]]:
    return [[
        {"text": "👍 İlgileniyorum", "callback_data": f"int:{job_id}"},
        {"text": "👎 Geç", "callback_data": f"skip:{job_id}"},
    ]]


def send_digest(tg: Telegram, rows: list[sqlite3.Row], header: str) -> list[int]:
    tg.send(header)
    sent = []
    for row in rows:
        tg.send(format_job(row), job_buttons(row["id"]))
        sent.append(row["id"])
    return sent


def handle_updates(tg: Telegram, db: Database, timeout: int = 0) -> list[Event]:
    """Read pending button presses and messages from your chat.

    Status buttons (👍, 👎, ✅) are recorded here. Everything is returned as events so the
    pipeline can act on them (tailor a CV, take a pasted posting). Telegram keeps updates
    for 24h, so the daily run catches presses even when no bot process is running.
    """
    offset = int(db.get_meta("telegram_offset", "0") or 0)
    updates = tg.call("getUpdates", offset=offset, timeout=timeout, allowed_updates=["callback_query", "message"])
    if updates:
        log.info("Telegram: %d update(s) from offset %d", len(updates), offset)
    events: list[Event] = []
    for upd in updates:
        db.set_meta("telegram_offset", str(upd["update_id"] + 1))
        if upd.get("message"):
            msg = upd["message"]
            if tg.chat_id and str(msg.get("chat", {}).get("id", "")) != str(tg.chat_id):
                log.warning("Ignoring message from unknown chat")
                continue
            text = (msg.get("text") or "").strip()
            if text.startswith("/"):
                events.append(Event(kind="command", text=text.split()[0].split("@")[0].lower()))
            elif text:
                reply_to = (msg.get("reply_to_message") or {}).get("message_id")
                events.append(Event(kind="text", text=text, reply_to=reply_to))
            continue
        cq = upd.get("callback_query")
        if not cq:
            continue
        chat_id = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
        if tg.chat_id and chat_id != str(tg.chat_id):
            log.warning("Ignoring button press from unknown chat %s", chat_id)
            continue
        action, _, job_id = (cq.get("data") or "").partition(":")
        if action not in ACTIONS or not job_id.isdigit() or db.get_job(int(job_id)) is None:
            log.warning("Ignoring button %r (unknown action or job)", cq.get("data"))
            continue
        log.info("Telegram button: %s", cq.get("data"))
        status = ACTIONS[action]
        current = db.get_job(int(job_id))["status"]
        if status == JobStatus.APPLIED and current in LATER_STAGES:
            status = None  # a company email already moved it further; ✅ must not move it back
        if status is not None:
            db.set_status(int(job_id), status)
        events.append(Event(kind="button", action=action, job_id=int(job_id)))
        label = ACK[action]
        try:
            tg.call("answerCallbackQuery", callback_query_id=cq["id"], text=label)
            msg = cq["message"]
            tg.call("editMessageReplyMarkup", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                    reply_markup={"inline_keyboard": [[{"text": label, "callback_data": "noop:0"}]]})
        except RuntimeError as exc:  # old callbacks can no longer be answered; the decision is saved anyway
            log.debug("Could not acknowledge button: %s", exc)
    return events


def find_chat_ids(tg: Telegram) -> list[tuple[str, str]]:
    """Chats that have messaged the bot: [(chat_id, name)]. Used once during setup."""
    seen: dict[str, str] = {}
    for upd in tg.call("getUpdates", timeout=0):
        chat = (upd.get("message") or {}).get("chat")
        if chat:
            seen[str(chat["id"])] = chat.get("username") or chat.get("first_name") or ""
    return list(seen.items())
