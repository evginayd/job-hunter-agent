"""Text helpers that understand Turkish characters."""

from __future__ import annotations

import html
import re

from bs4 import BeautifulSoup

# Map Turkish letters to ASCII *before* lowercasing: Python lowercases "İ" to
# "i" + combining dot, which breaks substring matching.
_TR_MAP = str.maketrans(
    {
        "İ": "i", "I": "i", "ı": "i",
        "Ş": "s", "ş": "s",
        "Ğ": "g", "ğ": "g",
        "Ü": "u", "ü": "u",
        "Ö": "o", "ö": "o",
        "Ç": "c", "ç": "c",
        "Â": "a", "â": "a",
        "Î": "i", "î": "i",
        "Û": "u", "û": "u",
    }
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize(text: str | None) -> str:
    """Lowercase ASCII-folded text with single spaces: 'Kıdemli Yazılım' -> 'kidemli yazilim'."""
    if not text:
        return ""
    folded = text.translate(_TR_MAP).lower()
    return _NON_ALNUM.sub(" ", folded).strip()


def contains_term(normalized_text: str, term: str) -> bool:
    """Whole-word (or whole-phrase) match on normalized text."""
    term_n = normalize(term)
    if not term_n:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(term_n)}(?![a-z0-9])", normalized_text) is not None


def html_to_text(raw_html: str | None) -> str:
    """Plain text from an HTML fragment (handles entity-escaped HTML, as Greenhouse returns)."""
    if not raw_html:
        return ""
    unescaped = html.unescape(raw_html)
    soup = BeautifulSoup(unescaped, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = soup.get_text("\n")
    lines = (line.strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)
