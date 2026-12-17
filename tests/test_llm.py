"""Checks the real SDK request shape against a mocked HTTP transport (no network, no key)."""

import json

import anthropic
import httpx2
import pytest

from conftest import make_score

from jobhunter.llm import LLM, LLMError, LLMNotConfigured
from jobhunter.models import JobScore


def _client(captured: dict, stop_reason: str = "end_turn") -> anthropic.Anthropic:
    def handler(request):
        body = json.loads(request.content)
        captured["body"] = body
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": make_score(82).model_dump_json()}],
            "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        })

    return anthropic.Anthropic(api_key="test", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


def test_parse_sends_schema_effort_and_cached_system(db):
    captured: dict = {}
    result = LLM(db, _client(captured)).parse(purpose="score", model="claude-haiku-5-5", system="S", user="U", schema=JobScore)
    body = captured["body"]
    assert result.score == 82
    assert body["output_config"]["effort"] == "low"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    # 1000 * 0.10 + 200 * 0.50 per million tokens
    assert db.usage_summary()["total_cost_usd"] == pytest.approx(0.0002)


def test_truncated_output_raises(db):
    with pytest.raises(LLMError):
        LLM(db, _client({}, stop_reason="max_tokens")).parse(purpose="score", model="m", system="S", user="U", schema=JobScore)


def test_missing_credentials_is_reported_clearly(db, monkeypatch, tmp_path):
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "no-such-dir"))
    with pytest.raises(LLMNotConfigured):
        LLM(db).parse(purpose="score", model="m", system="S", user="U", schema=JobScore)
