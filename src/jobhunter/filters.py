"""Free, rule-based pre-filter: drops obvious mismatches before any LLM call."""

from __future__ import annotations

from typing import Any

from jobhunter.text import contains_term, normalize


def _terms(value: Any) -> list[str]:
    """Settings lists may be nested for readability ([a, b], [c]); flatten them."""
    if isinstance(value, (list, tuple)):
        return [t for item in value for t in _terms(item)]
    return [str(value)] if value is not None else []


def prefilter(title: str, location: str, cfg: dict[str, Any]) -> tuple[bool, str | None]:
    """Return (keep, reason_if_dropped)."""
    title_n = normalize(title)

    for term in _terms(cfg.get("title_exclude")):
        if contains_term(title_n, term):
            return False, f"title has '{term}'"

    include = _terms(cfg.get("title_include"))
    if include and not any(contains_term(title_n, t) for t in include):
        return False, "title not a software role"

    location_n = normalize(location)
    if location_n:
        places = _terms(cfg.get("locations_include"))
        if places and not any(contains_term(location_n, p) for p in places):
            return False, f"location '{location}'"

    return True, None
