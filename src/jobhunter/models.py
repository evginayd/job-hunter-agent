"""Domain models."""

from __future__ import annotations

import hashlib
from enum import Enum

from pydantic import BaseModel, Field

from jobhunter.text import normalize

# Legal-form noise stripped from company names so "Insider A.Ş." == "Insider".
_COMPANY_SUFFIXES = {"a s", "as", "ltd", "sti", "ltd sti", "inc", "llc", "gmbh", "bv", "teknoloji", "technologies", "technology"}


def normalize_company(name: str) -> str:
    n = normalize(name)
    changed = True
    while changed:
        changed = False
        for suffix in sorted(_COMPANY_SUFFIXES, key=len, reverse=True):
            if n.endswith(" " + suffix):
                n = n[: -len(suffix) - 1].strip()
                changed = True
    return n


class Job(BaseModel):
    """A job posting as collected from any source."""

    source: str  # e.g. "greenhouse:insider", "gmail:linkedin"
    external_id: str
    title: str
    company: str
    location: str = ""
    url: str
    description: str = ""
    posted_at: str | None = None
    # Source-specific URL to fetch the full description later (SmartRecruiters lists omit it).
    detail_url: str | None = None

    @property
    def fingerprint(self) -> str:
        """Same company + same title = same job, whichever source it came from."""
        key = f"{normalize_company(self.company)}|{normalize(self.title)}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]


class JobStatus(str, Enum):
    NEW = "new"
    FILTERED_OUT = "filtered_out"
    CANDIDATE = "candidate"
    SCORED = "scored"
    INTERESTED = "interested"
    READY = "ready"  # tailored CV + cover letter sent to you
    SKIPPED = "skipped"
    APPLIED = "applied"
    # Set from the company's emails (reply tracking).
    ASSESSMENT = "assessment"  # test / case study
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"


# --- LLM output schemas ------------------------------------------------------


class RoleCategory(str, Enum):
    AI_LLM = "ai_llm"
    BACKEND = "backend"
    FULLSTACK = "fullstack"
    FRONTEND = "frontend"
    MOBILE = "mobile"
    DATA = "data"
    OTHER = "other"


class SeniorityFit(str, Enum):
    GOOD = "good"
    STRETCH = "stretch"
    TOO_SENIOR = "too_senior"


class LocationFit(str, Enum):
    ISTANBUL = "istanbul"
    TURKEY_OTHER = "turkey_other"
    REMOTE = "remote"
    ABROAD = "abroad"
    UNKNOWN = "unknown"


class InfoLevel(str, Enum):
    FULL = "full"
    TITLE_ONLY = "title_only"


class JobScore(BaseModel):
    score: int = Field(description="0-100 overall fit for this candidate")
    role_category: RoleCategory
    seniority_fit: SeniorityFit
    location_fit: LocationFit
    info_level: InfoLevel = Field(description="title_only if the posting had no real description")
    posting_language: str = Field(description="'tr' or 'en'")
    matched_skills: list[str]
    missing_skills: list[str]
    red_flags: list[str]
    summary_tr: str = Field(description="1-2 sentences in Turkish explaining the score")


class ExtractedJob(BaseModel):
    title: str
    company: str
    location: str
    link_id: int | None = Field(description="Number of the [L#] link that opens this job, or null")


class ExtractedJobs(BaseModel):
    is_job_alert: bool
    jobs: list[ExtractedJob]
