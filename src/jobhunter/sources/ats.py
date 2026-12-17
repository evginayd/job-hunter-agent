"""Public job-board APIs of applicant tracking systems (no scraping, no login).

Each ATS has a fetch function returning raw JSON and a pure `parse_*` function
turning it into `Job`s, so parsing is testable with saved fixtures.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable

import httpx

from jobhunter.models import Job
from jobhunter.text import html_to_text

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(20.0)
HEADERS = {"User-Agent": "jobhunter/0.1 (personal job search tool)"}


def _ms_to_iso(ms: int | None) -> str | None:
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="seconds")


# --- Greenhouse ---------------------------------------------------------------

def greenhouse_url(slug: str) -> str:
    return f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"


def parse_greenhouse(data: dict[str, Any], slug: str, company: str) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        jobs.append(
            Job(
                source=f"greenhouse:{slug}",
                external_id=str(j["id"]),
                title=j.get("title", "").strip(),
                company=j.get("company_name") or company,
                location=(j.get("location") or {}).get("name", "") or "",
                url=j.get("absolute_url", ""),
                description=html_to_text(j.get("content")),
                posted_at=j.get("first_published") or j.get("updated_at"),
            )
        )
    return jobs


# --- Lever --------------------------------------------------------------------

def lever_url(slug: str) -> str:
    return f"https://api.lever.co/v0/postings/{slug}?mode=json"


def parse_lever(data: list[dict[str, Any]], slug: str, company: str) -> list[Job]:
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        parts = [j.get("descriptionPlain") or ""]
        for block in j.get("lists") or []:
            parts.append(block.get("text", ""))
            parts.append(html_to_text(block.get("content")))
        parts.append(j.get("additionalPlain") or "")
        location = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        if j.get("workplaceType") == "remote" and "remote" not in location.lower():
            location = f"{location} (Remote)".strip()
        jobs.append(
            Job(
                source=f"lever:{slug}",
                external_id=j["id"],
                title=j.get("text", "").strip(),
                company=company,
                location=location or "",
                url=j.get("hostedUrl", ""),
                description="\n".join(p for p in parts if p).strip(),
                posted_at=_ms_to_iso(j.get("createdAt")),
            )
        )
    return jobs


# --- Ashby --------------------------------------------------------------------

def ashby_url(slug: str) -> str:
    return f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false"


def parse_ashby(data: dict[str, Any], slug: str, company: str) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locations = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        location = ", ".join(l for l in locations if l)
        if j.get("isRemote") and "remote" not in location.lower():
            location = f"{location} (Remote)".strip()
        jobs.append(
            Job(
                source=f"ashby:{slug}",
                external_id=j["id"],
                title=j.get("title", "").strip(),
                company=company,
                location=location,
                url=j.get("jobUrl") or j.get("applyUrl", ""),
                description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
                posted_at=j.get("publishedAt"),
            )
        )
    return jobs


# --- Workable -----------------------------------------------------------------

def workable_url(slug: str) -> str:
    return f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"


def parse_workable(data: dict[str, Any], slug: str, company: str) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        location = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
        if j.get("telecommuting"):
            location = f"{location} (Remote)".strip()
        jobs.append(
            Job(
                source=f"workable:{slug}",
                external_id=j.get("shortcode") or j.get("id") or j.get("url", ""),
                title=j.get("title", "").strip(),
                company=data.get("name") or company,
                location=location,
                url=j.get("url") or j.get("application_url", ""),
                description=html_to_text(j.get("description")),
                posted_at=j.get("published_on") or j.get("created_at"),
            )
        )
    return jobs


# --- SmartRecruiters ----------------------------------------------------------

def smartrecruiters_url(slug: str) -> str:
    return f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100"


def parse_smartrecruiters(data: dict[str, Any], slug: str, company: str) -> list[Job]:
    """The list endpoint has no description; `detail_url` is fetched later by `enrich_job`."""
    jobs = []
    for j in data.get("content", []):
        loc = j.get("location") or {}
        location = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("country")) if x)
        if loc.get("remote"):
            location = f"{location} (Remote)".strip()
        jobs.append(
            Job(
                source=f"smartrecruiters:{slug}",
                external_id=str(j["id"]),
                title=j.get("name", "").strip(),
                company=(j.get("company") or {}).get("name") or company,
                location=location or "",
                url=f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
                posted_at=j.get("releasedDate"),
                detail_url=j.get("ref"),
            )
        )
    return jobs


def parse_smartrecruiters_detail(data: dict[str, Any]) -> str:
    sections = (data.get("jobAd") or {}).get("sections") or {}
    parts = []
    for key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
        sec = sections.get(key) or {}
        if sec.get("text"):
            parts.append(f"{sec.get('title', '')}\n{html_to_text(sec['text'])}".strip())
    return "\n\n".join(parts)


# --- registry -----------------------------------------------------------------

ATS: dict[str, tuple[Callable[[str], str], Callable[..., list[Job]]]] = {
    "greenhouse": (greenhouse_url, parse_greenhouse),
    "lever": (lever_url, parse_lever),
    "ashby": (ashby_url, parse_ashby),
    "workable": (workable_url, parse_workable),
    "smartrecruiters": (smartrecruiters_url, parse_smartrecruiters),
}


def fetch_company(
    client: httpx.Client, ats: str, slug: str, company: str, query: str | None = None, location_hint: str | None = None
) -> list[Job]:
    """`query` adds board-specific filters (e.g. "country=tr" for SmartRecruiters).
    `location_hint` fixes boards whose location field is unusable (e.g. "Full-time")."""
    if ats not in ATS:
        raise ValueError(f"Unknown ATS '{ats}'. Known: {', '.join(ATS)}")
    url_fn, parse_fn = ATS[ats]
    url = url_fn(slug)
    if query:
        url += ("&" if "?" in url else "?") + query
    resp = client.get(url)
    resp.raise_for_status()
    jobs = parse_fn(resp.json(), slug, company)
    if location_hint:
        for job in jobs:
            if location_hint.lower() not in job.location.lower():
                job.location = f"{location_hint} ({job.location})" if job.location else location_hint
    return jobs


def fetch_all(companies: list[dict[str, Any]]) -> tuple[list[Job], dict[str, str]]:
    """Fetch every configured company. Returns (jobs, errors by company)."""
    jobs: list[Job] = []
    errors: dict[str, str] = {}
    with httpx.Client(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
        for c in companies:
            name = c.get("name") or c["slug"]
            try:
                found = fetch_company(client, c["ats"], c["slug"], name, c.get("query"), c.get("location_hint"))
                log.info("%-28s %-16s %4d jobs", name, c["ats"], len(found))
                jobs.extend(found)
            except Exception as exc:  # one broken board must not stop the run
                log.warning("%s (%s/%s) failed: %s", name, c["ats"], c["slug"], exc)
                errors[name] = str(exc)
    return jobs, errors


def enrich_job(client: httpx.Client, detail_url: str) -> str:
    """Fetch a full description for sources whose list endpoint omits it."""
    resp = client.get(detail_url)
    resp.raise_for_status()
    return parse_smartrecruiters_detail(resp.json())


def probe(slug: str) -> dict[str, dict[str, Any]]:
    """Try a slug on every ATS. Used to discover which board a company uses."""
    results: dict[str, dict[str, Any]] = {}
    with httpx.Client(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
        for ats in ATS:
            try:
                found = fetch_company(client, ats, slug, slug)
            except Exception as exc:
                results[ats] = {"ok": False, "error": type(exc).__name__}
                continue
            if not found:
                results[ats] = {"ok": True, "jobs": 0, "turkey": 0}
                continue
            tr = [j for j in found if any(k in j.location.lower() for k in ("istanbul", "i̇stanbul", "turkey", "türkiye", "turkiye", "ankara", "izmir"))]
            results[ats] = {"ok": True, "jobs": len(found), "turkey": len(tr), "company": found[0].company,
                            "sample": [f"{j.title} — {j.location}" for j in (tr or found)[:3]]}
    return results
