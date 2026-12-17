from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from jobhunter.config import Settings
from jobhunter.db import Database
from jobhunter.models import JobScore

ROOT = Path(__file__).resolve().parents[1]


class FakeLLM:
    """Stands in for jobhunter.llm.LLM: returns canned results, records calls."""

    def __init__(self, responses: dict[str, Any] | None = None):
        self.responses = responses or {}
        self.calls: list[dict[str, Any]] = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        result = self.responses[kwargs["purpose"]]
        return result(kwargs) if callable(result) else result


class FakeTelegram:
    def __init__(self, chat_id: str = "42", updates: list[dict] | None = None):
        self.chat_id = chat_id
        self.updates = updates or []
        self.sent: list[tuple[str, Any]] = []
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, **params):
        self.calls.append((method, params))
        if method == "getUpdates":
            return [u for u in self.updates if u["update_id"] >= params.get("offset", 0)]
        return True

    def send(self, text, buttons=None):
        self.sent.append((text, buttons))
        return {"message_id": len(self.sent)}

    def send_document(self, path, caption="", buttons=None):
        self.sent.append((f"[document {Path(path).name}] {caption}", buttons))
        return {"message_id": len(self.sent)}

    def texts(self) -> str:
        return "\n".join(text for text, _ in self.sent)


def make_score(score: int = 80, **overrides) -> JobScore:
    data = dict(
        score=score, role_category="backend", seniority_fit="good", location_fit="istanbul",
        info_level="full", posting_language="en", matched_skills=["Python"], missing_skills=["Go"],
        red_flags=[], summary_tr="İyi uyum.",
    )
    data.update(overrides)
    return JobScore.model_validate(data)


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "test.db")
    yield database
    database.close()


@pytest.fixture
def settings(tmp_path) -> Settings:
    import yaml

    prefs = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    return Settings(root=ROOT, data_dir=tmp_path, prefs=prefs, companies=[])
