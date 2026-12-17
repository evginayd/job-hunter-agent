"""Settings: YAML preferences from config/, secrets from the environment (.env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load_yaml(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@dataclass
class Settings:
    root: Path
    data_dir: Path
    prefs: dict[str, Any]
    companies: list[dict[str, Any]]
    telegram_token: str | None = None
    telegram_chat_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    # --- paths -----------------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobs.db"

    @property
    def profile_path(self) -> Path:
        return self.data_dir / "profile.yaml"

    @property
    def example_profile_path(self) -> Path:
        return self.root / "examples" / "profile.example.yaml"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    # --- sections --------------------------------------------------------
    def section(self, name: str) -> dict[str, Any]:
        return self.prefs.get(name, {}) or {}


def load_settings(root: Path | None = None) -> Settings:
    root = root or PROJECT_ROOT
    load_dotenv(root / ".env")
    data_dir = Path(os.environ.get("JOBHUNTER_DATA_DIR") or root / "data")
    data_dir.mkdir(parents=True, exist_ok=True)

    prefs = _load_yaml(root / "config" / "settings.yaml")
    companies_file = root / "config" / "companies.yaml"
    companies = (_load_yaml(companies_file) or {}).get("companies", []) if companies_file.exists() else []

    return Settings(
        root=root,
        data_dir=data_dir,
        prefs=prefs,
        companies=companies,
        telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN") or None,
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID") or None,
    )
