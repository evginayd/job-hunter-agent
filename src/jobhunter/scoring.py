"""LLM scoring of a job against the candidate's profile."""

from __future__ import annotations

from jobhunter.llm import LLM
from jobhunter.models import JobScore

MAX_DESCRIPTION_CHARS = 12_000

SCORING_INSTRUCTIONS = """You screen job postings for one candidate and score how worthwhile it is \
for them to apply. You are honest: a low score saves the candidate time.

Scoring guide (0-100):
- 85-100: junior/new-grad software role in the candidate's target areas, Istanbul or remote from Türkiye, \
most must-have skills present.
- 70-84: good fit with one or two gaps (a missing secondary skill, other Turkish city, \
1-2 years experience asked but junior-friendly).
- 50-69: plausible stretch (adjacent role, notable skill gaps, abroad but relocation offered).
- 25-49: weak fit (mostly different stack, clearly mid-level, unrelated domain skills required).
- 0-24: not a fit (senior/lead, non-software role, internship-only, location impossible).

Considerations, in order of weight:
1. Seniority: the candidate is a new graduate with internships and founding-team project work. \
Postings asking 3+ years of professional experience are too_senior: score at most 30. \
2 years asked: stretch, at most 55. 1 year or "0-2 years": stretch, can still score well. \
A line "Kıdem düzeyi"/"Seniority level" comes from LinkedIn: "Orta-Üst Düzey"/"Mid-Senior level", \
"Direktör"/"Director" or "Yönetici"/"Executive" means the company expects experience: at most 55 \
unless the text itself welcomes new graduates or juniors. "Giriş düzeyi"/"Entry level" is a good sign.
2. Role area: follow the candidate's target role priority.
3. Location: Istanbul > remote from Türkiye > other Turkish cities > abroad.
4. Skills: count only skills that appear in the profile. Never assume skills the profile does not show.

If the posting has only a title, company and location (no real description), set info_level=title_only \
and judge from the title alone without going above 75.
Write summary_tr in Turkish, 1-2 short sentences, concrete (mention the decisive factors).
red_flags: things like unpaid, very long hours, unclear company, commission-only, requires relocation abroad.

The candidate's profile:
<profile>
{profile}
</profile>"""


def build_system_prompt(profile_text: str) -> str:
    return SCORING_INSTRUCTIONS.format(profile=profile_text)


def build_job_prompt(title: str, company: str, location: str, description: str) -> str:
    desc = (description or "").strip()
    if len(desc) > MAX_DESCRIPTION_CHARS:
        desc = desc[:MAX_DESCRIPTION_CHARS] + "\n[...description shortened...]"
    return (
        f"Title: {title}\nCompany: {company}\nLocation: {location or 'not stated'}\n\n"
        f"Description:\n{desc or '(no description - title only)'}"
    )


def score_job(
    llm: LLM, model: str, system_prompt: str, title: str, company: str, location: str, description: str,
    effort: str = "medium",
) -> JobScore:
    result = llm.parse(
        purpose="score",
        model=model,
        system=system_prompt,
        user=build_job_prompt(title, company, location, description),
        schema=JobScore,
        max_tokens=2000,
        effort=effort,
    )
    result.score = max(0, min(100, result.score))
    return result
