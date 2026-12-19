"""SQLite storage: jobs, processed emails, LLM usage, small key/value state."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from jobhunter.models import Job, JobScore, JobStatus

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint   TEXT NOT NULL UNIQUE,
    source        TEXT NOT NULL,
    external_id   TEXT NOT NULL,
    title         TEXT NOT NULL,
    company       TEXT NOT NULL,
    location      TEXT NOT NULL DEFAULT '',
    url           TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',
    detail_url    TEXT,
    posted_at     TEXT,
    first_seen    TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'new',
    filter_reason TEXT,
    score         INTEGER,
    score_json    TEXT,
    scored_at     TEXT,
    notified_at   TEXT,
    decided_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS processed_emails (
    message_id   TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL,
    jobs_found   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                TEXT NOT NULL,
    purpose           TEXT NOT NULL,
    model             TEXT NOT NULL,
    input_tokens      INTEGER NOT NULL,
    output_tokens     INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd          REAL NOT NULL
);

-- One row per job you said 👍 to: the tailored documents and their fact-check.
CREATE TABLE IF NOT EXISTS applications (
    job_id      INTEGER PRIMARY KEY REFERENCES jobs(id),
    state       TEXT NOT NULL,  -- awaiting_description | ready | failed
    language    TEXT,
    dir         TEXT,
    pdf_path    TEXT,
    issues_json TEXT,
    error       TEXT,
    cost_usd    REAL NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Every inbox email the reply tracker looked at. related=0: not about an application
-- (sender and subject are not kept for those).
CREATE TABLE IF NOT EXISTS email_events (
    message_id   TEXT PRIMARY KEY,
    thread_id    TEXT,
    received_at  TEXT,
    related      INTEGER NOT NULL,
    kind         TEXT,
    job_id       INTEGER REFERENCES jobs(id),
    sender       TEXT,
    subject      TEXT,
    summary_tr   TEXT,
    action_tr    TEXT,
    deadline     TEXT,
    processed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_events_job ON email_events(job_id);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path | str):
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)")}
        if "closed_at" not in cols:  # added after the first release
            self.conn.execute("ALTER TABLE jobs ADD COLUMN closed_at TEXT")
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # --- jobs ------------------------------------------------------------
    def upsert_job(self, job: Job) -> tuple[int, bool]:
        """Insert a job, or enrich the existing one. Returns (job_id, is_new).

        When the same job arrives from a richer source (e.g. LinkedIn alert first,
        company ATS later), keep the longer description and the direct ATS link.
        """
        row = self.conn.execute(
            "SELECT id, description, source FROM jobs WHERE fingerprint = ?", (job.fingerprint,)
        ).fetchone()
        if row is None:
            cur = self.conn.execute(
                """INSERT INTO jobs (fingerprint, source, external_id, title, company, location, url,
                                     description, detail_url, posted_at, first_seen, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    job.fingerprint, job.source, job.external_id, job.title, job.company, job.location,
                    job.url, job.description, job.detail_url, job.posted_at, now_iso(), JobStatus.NEW.value,
                ),
            )
            self.conn.commit()
            return int(cur.lastrowid), True

        if len(job.description) > len(row["description"] or ""):
            self.conn.execute(
                "UPDATE jobs SET description = ?, url = ?, source = ?, location = CASE WHEN ? != '' THEN ? ELSE location END WHERE id = ?",
                (job.description, job.url, job.source, job.location, job.location, row["id"]),
            )
            self.conn.commit()
        return int(row["id"]), False

    def jobs_with_status(self, status: JobStatus, limit: int | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM jobs WHERE status = ? ORDER BY id"
        params: list[Any] = [status.value]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return list(self.conn.execute(sql, params))

    def find_job(self, fingerprint: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()

    def get_job(self, job_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def set_status(self, job_id: int, status: JobStatus, reason: str | None = None, at: str | None = None) -> None:
        """`at`: when it happened, if not now (e.g. the date of the email that showed it)."""
        decided = (at or now_iso()) if status in (JobStatus.INTERESTED, JobStatus.SKIPPED, JobStatus.APPLIED) else None
        self.conn.execute(
            "UPDATE jobs SET status = ?, filter_reason = COALESCE(?, filter_reason), decided_at = COALESCE(?, decided_at) WHERE id = ?",
            (status.value, reason, decided, job_id),
        )
        self.conn.commit()

    def mark_closed(self, job_id: int) -> None:
        """The posting no longer takes applications: never sent, never tailored."""
        self.conn.execute("UPDATE jobs SET closed_at = COALESCE(closed_at, ?) WHERE id = ?", (now_iso(), job_id))
        self.conn.commit()

    def close_missing(self, source: str, seen_fingerprints: set[str]) -> int:
        """Sync with a company board just read: jobs gone from it are closed, jobs on it are open.

        Compared by fingerprint (company + title), which stays the same when a job first seen in
        an email alert is later found on the board. Returns how many were newly closed."""
        rows = self.conn.execute("SELECT id, fingerprint, closed_at FROM jobs WHERE source = ?", (source,)).fetchall()
        closed = 0
        for r in rows:
            if r["fingerprint"] in seen_fingerprints:
                if r["closed_at"]:
                    self.conn.execute("UPDATE jobs SET closed_at = NULL WHERE id = ?", (r["id"],))
            elif not r["closed_at"]:
                self.conn.execute("UPDATE jobs SET closed_at = ? WHERE id = ?", (now_iso(), r["id"]))
                closed += 1
        self.conn.commit()
        return closed

    def set_description(self, job_id: int, description: str) -> None:
        self.conn.execute("UPDATE jobs SET description = ? WHERE id = ?", (description, job_id))
        self.conn.commit()

    def save_score(self, job_id: int, score: JobScore) -> None:
        self.conn.execute(
            "UPDATE jobs SET status = ?, score = ?, score_json = ?, scored_at = ? WHERE id = ?",
            (JobStatus.SCORED.value, score.score, score.model_dump_json(), now_iso(), job_id),
        )
        self.conn.commit()

    def digest_candidates(self, min_score: int, limit: int, min_score_title_only: int | None = None) -> list[sqlite3.Row]:
        """Unsent scored jobs above the threshold. Title-only postings (e.g. from LinkedIn alerts,
        which carry no description) are scored conservatively, so they get their own threshold."""
        title_only = min_score if min_score_title_only is None else min_score_title_only
        return list(
            self.conn.execute(
                """SELECT * FROM jobs WHERE status = ? AND notified_at IS NULL AND closed_at IS NULL
                     AND score >= CASE WHEN json_extract(score_json, '$.info_level') = 'title_only' THEN ? ELSE ? END
                   ORDER BY score DESC, id LIMIT ?""",
                (JobStatus.SCORED.value, title_only, min_score, limit),
            )
        )

    def mark_notified(self, job_ids: Iterable[int]) -> None:
        ts = now_iso()
        self.conn.executemany("UPDATE jobs SET notified_at = ? WHERE id = ?", [(ts, i) for i in job_ids])
        self.conn.commit()

    def status_counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self.conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")}

    def top_scored(self, min_score: int = 0, limit: int = 20) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM jobs WHERE score IS NOT NULL AND score >= ? ORDER BY score DESC LIMIT ?",
                (min_score, limit),
            )
        )

    # --- emails ----------------------------------------------------------
    def email_processed(self, message_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM processed_emails WHERE message_id = ?", (message_id,)).fetchone() is not None

    def mark_email_processed(self, message_id: str, jobs_found: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO processed_emails (message_id, processed_at, jobs_found) VALUES (?, ?, ?)",
            (message_id, now_iso(), jobs_found),
        )
        self.conn.commit()

    def was_job_alert(self, message_id: str) -> bool:
        """An email the alert reader already turned into postings (so it is not a reply)."""
        row = self.conn.execute("SELECT jobs_found FROM processed_emails WHERE message_id = ?", (message_id,)).fetchone()
        return row is not None and row["jobs_found"] > 0

    # --- reply tracking --------------------------------------------------
    def email_tracked(self, message_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM email_events WHERE message_id = ?", (message_id,)).fetchone() is not None

    def save_email_event(self, message_id: str, related: bool, **fields: Any) -> None:
        allowed = {"thread_id", "received_at", "kind", "job_id", "sender", "subject", "summary_tr", "action_tr", "deadline"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown email event fields: {unknown}")
        cols = ["message_id", "related", "processed_at", *fields]
        self.conn.execute(
            f"INSERT OR REPLACE INTO email_events ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            (message_id, int(related), now_iso(), *fields.values()),
        )
        self.conn.commit()

    def jobs_in_statuses(self, statuses: Iterable[JobStatus], limit: int = 200) -> list[sqlite3.Row]:
        values = [s.value for s in statuses]
        return list(self.conn.execute(
            f"SELECT * FROM jobs WHERE status IN ({', '.join('?' * len(values))}) "
            "ORDER BY COALESCE(decided_at, first_seen) DESC, id DESC LIMIT ?",
            (*values, limit),
        ))

    def last_email_event(self, job_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM email_events WHERE job_id = ? ORDER BY received_at DESC LIMIT 1", (job_id,)
        ).fetchone()

    # --- LLM usage -------------------------------------------------------
    def record_usage(self, purpose: str, model: str, input_tokens: int, output_tokens: int, cache_read: int, cost: float) -> None:
        self.conn.execute(
            """INSERT INTO llm_usage (ts, purpose, model, input_tokens, output_tokens, cache_read_tokens, cost_usd)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (now_iso(), purpose, model, input_tokens, output_tokens, cache_read, cost),
        )
        self.conn.commit()

    def usage_summary(self, since_iso: str | None = None) -> dict[str, Any]:
        sql = "SELECT purpose, COUNT(*) AS calls, SUM(input_tokens) AS inp, SUM(output_tokens) AS outp, SUM(cost_usd) AS cost FROM llm_usage"
        params: list[Any] = []
        if since_iso:
            sql += " WHERE ts >= ?"
            params.append(since_iso)
        sql += " GROUP BY purpose"
        rows = list(self.conn.execute(sql, params))
        return {
            "by_purpose": {r["purpose"]: dict(r) for r in rows},
            "total_cost_usd": round(sum(r["cost"] or 0 for r in rows), 4),
        }

    # --- applications ----------------------------------------------------
    def get_application(self, job_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()

    def save_application(self, job_id: int, state: str, **fields: Any) -> None:
        """Insert or update; only the given fields change."""
        allowed = {"language", "dir", "pdf_path", "issues_json", "error", "cost_usd"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown application fields: {unknown}")
        now = now_iso()
        self.conn.execute(
            "INSERT INTO applications (job_id, state, created_at, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(job_id) DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at",
            (job_id, state, now, now),
        )
        for key, value in fields.items():
            self.conn.execute(f"UPDATE applications SET {key} = ? WHERE job_id = ?", (value, job_id))
        self.conn.commit()

    def applications_in_state(self, state: str) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM applications WHERE state = ? ORDER BY updated_at", (state,)))

    def forget_unfinished_application(self, job_id: int) -> None:
        self.conn.execute("DELETE FROM applications WHERE job_id = ? AND state != 'ready'", (job_id,))
        self.conn.commit()

    def tailored_since(self, since_iso: str) -> int:
        """How many tailoring runs finished (ready or failed) since a time: the daily cost guard."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM applications WHERE state IN ('ready', 'failed') AND updated_at >= ?", (since_iso,)
        ).fetchone()
        return int(row["n"])

    def jobs_to_tailor(self) -> list[sqlite3.Row]:
        """👍 jobs not tried yet. Failed ones wait for the 🔁 button instead of retrying every run."""
        return list(self.conn.execute(
            """SELECT j.* FROM jobs j LEFT JOIN applications a ON a.job_id = j.id
               WHERE j.status = ? AND a.job_id IS NULL ORDER BY j.decided_at, j.id""",
            (JobStatus.INTERESTED.value,),
        ))

    # --- meta ------------------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
        self.conn.commit()


def score_from_row(row: sqlite3.Row) -> JobScore | None:
    return JobScore.model_validate(json.loads(row["score_json"])) if row["score_json"] else None
