"""The candidate's master profile: the only facts the agent may use."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from jobhunter.config import Settings

log = logging.getLogger(__name__)

LANGS = ("en", "tr")


class Text(BaseModel):
    """A text in English and Turkish. A plain string in YAML means 'same in both'."""

    en: str
    tr: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _from_str(cls, value: Any) -> Any:
        if isinstance(value, (str, int, float)):
            return {"en": str(value), "tr": str(value)}
        return value

    def get(self, lang: str) -> str:
        return (self.tr or self.en) if lang == "tr" else self.en


class Bullet(BaseModel):
    id: str
    en: str
    tr: str | None = None

    def get(self, lang: str) -> str:
        return (self.tr or self.en) if lang == "tr" else self.en


class Entry(BaseModel):
    id: str
    title: Text
    dates: Text = Field(default_factory=lambda: Text(en=""))
    meta: Text | None = None
    bullets: list[Bullet] = Field(default_factory=list)


class SkillGroup(BaseModel):
    id: str
    name: Text
    items: dict[str, list[str]]

    @field_validator("items", mode="before")
    @classmethod
    def _same_items(cls, value: Any) -> Any:
        return {"en": value, "tr": value} if isinstance(value, list) else value

    def get(self, lang: str) -> list[str]:
        return self.items.get(lang) or self.items.get("en", [])


class Contact(BaseModel):
    location: Text
    phone: str | None = None
    email: str | None = None
    links: list[tuple[str, str]] = Field(default_factory=list)  # (label, url)


class Profile(BaseModel):
    name: str
    photo: str | None = None
    contact: Contact
    status_line: Text | None = None
    headlines: dict[str, list[str]]
    summaries: dict[str, list[str]]
    status: dict[str, str] = Field(default_factory=dict)
    targets: dict[str, list[str]] = Field(default_factory=dict)
    experience: list[Entry] = Field(default_factory=list)
    projects: list[Entry] = Field(default_factory=list)
    education: list[Entry] = Field(default_factory=list)
    skills: list[SkillGroup] = Field(default_factory=list)
    footer: Text | None = None

    @model_validator(mode="after")
    def _unique_ids(self) -> "Profile":
        ids = [e.id for e in self.entries()] + [b.id for e in self.entries() for b in e.bullets] + [s.id for s in self.skills]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"Duplicate ids in profile: {sorted(dupes)}")
        return self

    # --- lookups -------------------------------------------------------------
    def entries(self) -> list[Entry]:
        return [*self.experience, *self.projects, *self.education]

    def entry(self, entry_id: str) -> Entry | None:
        return next((e for e in self.entries() if e.id == entry_id), None)

    def bullet(self, bullet_id: str) -> Bullet | None:
        return next((b for e in self.entries() for b in e.bullets if b.id == bullet_id), None)

    def skill_items(self, lang: str) -> list[str]:
        return [item for g in self.skills for item in g.get(lang)]

    def all_text(self) -> str:
        """Every fact in the profile, both languages (used for grounding checks)."""
        parts: list[str] = []
        for lang in LANGS:
            parts += self.headlines.get(lang, []) + self.summaries.get(lang, [])
            for e in self.entries():
                parts += [e.title.get(lang), e.dates.get(lang), e.meta.get(lang) if e.meta else ""]
                parts += [b.get(lang) for b in e.bullets]
            parts += self.skill_items(lang)
            parts += [self.footer.get(lang) if self.footer else "", self.status_line.get(lang) if self.status_line else ""]
        parts += list(self.status.values()) + [t for values in self.targets.values() for t in values]
        return "\n".join(p for p in parts if p)


def load_profile(settings: Settings) -> Profile:
    path: Path = settings.profile_path
    if not path.exists():
        log.warning("No %s found; using the example profile. Copy and edit it.", path)
        path = settings.example_profile_path
    with path.open(encoding="utf-8") as f:
        return Profile.model_validate(yaml.safe_load(f) or {})


def render_profile(profile: Profile, with_ids: bool = False, langs: tuple[str, ...] = ("en",)) -> str:
    """Plain-text view of the profile for prompts. Never includes contact details.

    Output is deterministic (same profile -> same bytes) so prompt caching works.
    """
    lines: list[str] = []
    for lang in langs:
        if len(langs) > 1:
            lines.append(f"===== Language: {lang} =====")
        lines.append(f"Name: {profile.name}")
        for k, v in profile.status.items():
            lines.append(f"{k}: {v}")
        for k, v in profile.targets.items():
            lines.append(f"target {k}: {', '.join(v)}")
        lines.append("Headlines used before: " + " / ".join(profile.headlines.get(lang, [])))
        for i, s in enumerate(profile.summaries.get(lang, []), 1):
            lines.append(f"Summary used before #{i}: {s}")
        for section, entries in (("EXPERIENCE", profile.experience), ("PROJECTS", profile.projects), ("EDUCATION", profile.education)):
            lines.append(f"\n{section}")
            for e in entries:
                head = f"[{e.id}] " if with_ids else ""
                lines.append(f"- {head}{e.title.get(lang)} ({e.dates.get(lang)})")
                if e.meta:
                    lines.append(f"    {e.meta.get(lang)}")
                for b in e.bullets:
                    bid = f"[{b.id}] " if with_ids else ""
                    lines.append(f"    * {bid}{b.get(lang)}")
        lines.append("\nSKILLS")
        for g in profile.skills:
            gid = f"[{g.id}] " if with_ids else ""
            lines.append(f"- {gid}{g.name.get(lang)}: {', '.join(g.get(lang))}")
        if profile.footer:
            lines.append(f"\nLanguages & certificates: {profile.footer.get(lang)}")
        lines.append("")
    return "\n".join(lines).strip()
