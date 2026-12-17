"""Thin wrapper over the Claude API: structured outputs + cost tracking."""

from __future__ import annotations

import logging
from typing import Any, TypeVar

import anthropic
from pydantic import BaseModel

from jobhunter.db import Database

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

# USD per million tokens (input, output). Haiku price applies to prompts up to 100K tokens.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}


# Models whose policy refusals the API can retry on another model inside the same call.
# Haiku has no server-side fallback.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5"}


class LLMError(RuntimeError):
    """The call completed but gave no usable answer (refusal, truncated output)."""


class LLMNotConfigured(RuntimeError):
    """No Claude credentials: set ANTHROPIC_API_KEY in .env."""


def estimate_cost(model: str, usage: Any) -> float:
    in_price, out_price = PRICES.get(model, (0.0, 0.0))
    inp = usage.input_tokens or 0
    out = usage.output_tokens or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    return (inp * in_price + cache_write * in_price * 1.25 + cache_read * in_price * 0.1 + out * out_price) / 1_000_000


class LLM:
    def __init__(self, db: Database, client: anthropic.Anthropic | None = None):
        self.db = db
        self._client = client

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            # Reads ANTHROPIC_API_KEY (or an `ant auth login` profile) from the environment.
            # Unattended daily runs: allow slow connections and retry transient failures more.
            self._client = anthropic.Anthropic(
                timeout=anthropic.Timeout(120.0, connect=15.0), max_retries=4
            )
        return self._client

    def parse(
        self,
        *,
        purpose: str,
        model: str,
        system: str,
        user: str,
        schema: type[T],
        max_tokens: int = 4000,
        effort: str = "low",
    ) -> T:
        """One structured-output call. The system prompt is cached (it holds the stable profile)."""
        request: dict[str, Any] = dict(
            model=model,
            max_tokens=max_tokens,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_format=schema,
            output_config={"effort": effort},
        )
        try:
            if model in FALLBACK_MODELS:
                response = self.client.beta.messages.parse(**request, betas=[FALLBACK_BETA], fallbacks="default")
            else:
                response = self.client.messages.parse(**request)
        except anthropic.CredentialsError as exc:
            raise LLMNotConfigured(f"Claude credentials could not be loaded: {exc}") from exc
        except TypeError as exc:  # raised by the SDK before any request when no credentials resolve
            if "authentication" in str(exc).lower():
                raise LLMNotConfigured("No Claude credentials: set ANTHROPIC_API_KEY in .env") from exc
            raise
        usage = response.usage
        cost = estimate_cost(model, usage)
        self.db.record_usage(
            purpose, model, usage.input_tokens or 0, usage.output_tokens or 0,
            getattr(usage, "cache_read_input_tokens", 0) or 0, cost,
        )
        if response.stop_reason == "refusal":
            raise LLMError(f"{purpose}: model declined the request")
        if response.stop_reason == "max_tokens":
            raise LLMError(f"{purpose}: output hit max_tokens={max_tokens}")
        if response.parsed_output is None:
            raise LLMError(f"{purpose}: no parsed output (stop_reason={response.stop_reason})")
        return response.parsed_output
