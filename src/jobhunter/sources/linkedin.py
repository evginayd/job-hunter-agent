"""Descriptions of LinkedIn postings that arrive in job-alert emails with only a title.

LinkedIn shows each posting on a public page that needs no login; this reads that page for the
description and LinkedIn's seniority label. No account is used. It is light on purpose: only jobs
that already passed the free title filter, a few seconds apart, and it stops for the day as soon
as LinkedIn pushes back (the agent then falls back to the title, as before).
"""

from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0 Safari/537.36",
    "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
}
TIMEOUT = httpx.Timeout(20.0)
_JOB_ID = re.compile(r"^\d{6,}$")


class LinkedInBlocked(RuntimeError):
    """LinkedIn refused (429/999/403): stop asking until the next run."""


@dataclass
class Posting:
    text: str     # criteria lines + description, "" if the page had none
    closed: bool  # "No longer accepting applications" / "Artık başvuru kabul etmiyor"


def is_closed(html: str) -> bool:
    return BeautifulSoup(html, "html.parser").select_one(".closed-job__flavor--closed") is not None


def is_linkedin_job(source: str, external_id: str) -> bool:
    return source == "gmail:linkedin" and bool(_JOB_ID.match(external_id or ""))


def parse_posting(html: str) -> str:
    """'Kıdem düzeyi: …' style criteria lines, a blank line, then the description. '' if none."""
    soup = BeautifulSoup(html, "html.parser")
    body = soup.select_one(".show-more-less-html__markup") or soup.select_one(".description__text")
    if body is None:
        return ""
    for br in body.find_all("br"):
        br.replace_with("\n")
    lines = (line.strip() for line in body.get_text("\n").splitlines())
    description = "\n".join(line for line in lines if line)
    criteria = []
    for item in soup.select(".description__job-criteria-item"):
        name = item.select_one(".description__job-criteria-subheader")
        value = item.select_one(".description__job-criteria-text")
        if name and value:
            criteria.append(f"{name.get_text(' ', strip=True)}: {value.get_text(' ', strip=True)}")
    return ("\n".join(criteria) + "\n\n" + description).strip() if description else ""


def fetch_posting(client: httpx.Client, job_id: str) -> Posting:
    resp = client.get(GUEST_URL.format(job_id=job_id))
    if resp.status_code in (403, 429, 999):
        raise LinkedInBlocked(f"HTTP {resp.status_code}")
    if resp.status_code in (404, 410):  # removed
        return Posting("", closed=True)
    resp.raise_for_status()
    return Posting(parse_posting(resp.text), closed=is_closed(resp.text))


def fetch_many(job_ids: list[str], pause: tuple[float, float] = (2.0, 5.0),
               cooldown: float = 60.0) -> dict[str, Posting]:
    """{job_id: Posting} for the pages that could be read.

    LinkedIn answers "too many requests" now and then: wait a minute and try once more; if it
    still refuses, stop and leave the rest for the next run."""
    found: dict[str, Posting] = {}
    with httpx.Client(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
        for i, job_id in enumerate(job_ids):
            if i:
                time.sleep(random.uniform(*pause))
            try:
                try:
                    found[job_id] = fetch_posting(client, job_id)
                except LinkedInBlocked:
                    time.sleep(cooldown)
                    found[job_id] = fetch_posting(client, job_id)
            except LinkedInBlocked as exc:
                log.warning("LinkedIn stopped answering (%s); %d posting(s) left for the next run.",
                            exc, len(job_ids) - i)
                break
            except httpx.HTTPError as exc:
                log.warning("LinkedIn job %s: %s", job_id, exc)
    closed = sum(p.closed for p in found.values())
    log.info("LinkedIn: %d of %d posting(s) read, %d closed", len(found), len(job_ids), closed)
    return found
