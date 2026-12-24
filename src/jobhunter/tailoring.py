"""Tailor the CV and write a cover letter for one posting, using only facts from the profile.

Flow: draft (strong model) -> fact-check (rules, then a cheap model) -> one repair pass if needed.
Whatever the checks still flag after the repair is shown to you as a warning; nothing is hidden.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

from jobhunter.llm import LLM
from jobhunter.profile import Profile, render_profile
from jobhunter.text import normalize

log = logging.getLogger(__name__)

MAX_POSTING_CHARS = 12_000


# --- LLM output schemas ------------------------------------------------------


class TailoredBullet(BaseModel):
    source_id: str = Field(description="id of the ONE profile bullet this bullet is based on, e.g. rag.what")
    text: str


class TailoredEntry(BaseModel):
    entry_id: str = Field(description="id of the profile entry, e.g. craftopiq")
    bullets: list[TailoredBullet]


class SkillLine(BaseModel):
    group_id: str
    items: list[str] = Field(description="items copied verbatim from that profile skill group")


class TailoredCV(BaseModel):
    headline: str
    summary: str
    sections_order: Literal["experience_first", "projects_first"]
    experience: list[TailoredEntry]
    projects: list[TailoredEntry]
    skills: list[SkillLine]
    cover_letter: str = Field(description="plain text, paragraphs separated by a blank line")
    notes_tr: str = Field(description="Turkish, 1-3 sentences: what you emphasized for this posting and why")
    gaps_tr: list[str] = Field(description="Turkish: posting requirements the profile does not show")


class FactIssue(BaseModel):
    where: str = Field(description="e.g. 'summary', 'bullet rag.what', 'cover letter'")
    claim: str = Field(description="the exact words that are not supported")
    problem: str


class FactCheck(BaseModel):
    issues: list[FactIssue]


# --- prompts -----------------------------------------------------------------

TAILOR_INSTRUCTIONS = """You tailor a new graduate's CV and write a cover letter for one job posting.

The candidate's profile below is the ONLY source of facts. A recruiter may ask about any line, so every claim
must be true according to the profile. Write in {language_name}.

CV rules
1. Bullets: each bullet is based on exactly ONE profile bullet, named by its id in source_id. Rewrite it to
   lead with what matters for this posting: shorten, reorder clauses, drop details. Never add a technology,
   number, scope, outcome, responsibility or title that its source bullet does not state. You may use the
   posting's word for something only if it names exactly what the source bullet says.
   Keep [text](url) links and **bold** from the source when you keep that part.
2. Selection: keep every experience entry, in the profile's order (newest first); cut weaker bullets instead.
   Pick the projects that best fit the posting, most relevant first, and drop unrelated ones. The whole CV must fit one A4 page: at most 13 bullets in total, each under
   230 characters. Order entries and bullets by relevance to the posting.
3. sections_order: "projects_first" when the projects match the posting better than the jobs do (common for
   AI/LLM roles), otherwise "experience_first".
4. Headline: one line of at most 65 characters in the style of the headlines used before, focused on the area of
   this posting that the profile actually supports. Never "Senior", "Lead" or a level the profile doesn't show.
5. Summary: 2-3 sentences, under 420 characters, built from profile facts, aimed at this role type. No company
   name, no buzzwords, no claims of years of experience.
6. Skills: for each skill group keep the items relevant to the posting, most relevant first, copied verbatim.
   Order groups by relevance. Never add an item, even one the posting asks for.

Cover letter rules
7. 170-260 words, {language_name}. Start with a greeting to the hiring team, end with the candidate's name.
   Paragraph 1: the role and why this company/role, using only what the posting actually says about them.
   Use the right tense for dates: compare them with today's date given with the posting.
   Paragraph 2-3: two or three concrete pieces of evidence from the profile mapped to the posting's needs.
   Last: availability (from the profile) and a short close. Plain, specific, confident; no clichés like
   "I am writing to express my interest", no flattery, no claims the profile doesn't support. Don't apologise
   for gaps.

For the candidate (in Turkish)
8. notes_tr: what you emphasized and why. gaps_tr: requirements in the posting that the profile doesn't show
   (empty list if none). Be honest; this helps the candidate prepare for the interview.

The candidate's profile (ids in brackets):
<profile>
{profile}
</profile>"""

CHECK_INSTRUCTIONS = """You are a strict fact-checker for a CV and cover letter written for a candidate.

The candidate's profile below is the only source of truth. List every claim in the documents that the profile
does not support:
- technologies, tools, methods or domains not in the profile, or claimed for the wrong project or job
- numbers, durations, team sizes, outcomes or results not in the profile
- inflated roles or scope (e.g. "led", "architected", "years of experience") the profile doesn't state
- a bullet saying more than its own source bullet (each bullet is shown with its source)

Do NOT flag: rewording or shortening, choice of emphasis, statements about the employer taken from the job
posting, generic motivation ("I'd like to learn..."), the candidate's availability or location if the profile
states them. Return an empty list when everything is supported.

The candidate's profile (ids in brackets):
<profile>
{profile}
</profile>"""

LANGUAGE_NAMES = {"en": "English", "tr": "Turkish"}


def _posting_block(title: str, company: str, location: str, description: str, today: str) -> str:
    desc = (description or "").strip()
    if len(desc) > MAX_POSTING_CHARS:
        desc = desc[:MAX_POSTING_CHARS] + "\n[... posting truncated ...]"
    if not desc:
        desc = "(Only the title is known. Tailor to what this title usually means; keep the CV broad.)"
    return f"Today's date: {today}\n<posting>\nTitle: {title}\nCompany: {company}\nLocation: {location or '-'}\n\n{desc}\n</posting>"


# --- rule-based checks (free, deterministic) ---------------------------------

_NUM = re.compile(r"\d[\d.,]*")
_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
# Candidate terms: words with a capital letter, a digit or + # . / inside (Kubernetes, AWS, C#, Node.js).
_WORD = re.compile(r"(?<![\w.#+])([A-Za-zÇĞİÖŞÜçğıöşü][\w+#./-]*[\w+#])(?![\w+#])")


def _digits(text: str) -> set[str]:
    return {re.sub(r"[.,]", "", m) for m in _NUM.findall(text)}


def _looks_technical(word: str) -> bool:
    return word[0].isupper() or bool(re.search(r"[A-Z0-9+#./]", word[1:]))


# Capitalised function words that start sentences in postings; never a skill.
_COMMON = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "if", "in", "is", "it", "of", "on", "or",
    "our", "the", "this", "that", "to", "we", "what", "who", "with", "you", "your", "will", "can", "must",
    "bu", "biz", "siz", "sen", "ve", "ile", "icin", "olarak", "en", "da", "de", "ki",
}


def posting_only_terms(posting: str, profile: Profile, company: str) -> set[str]:
    """Capitalised or technical-looking words in the posting that appear nowhere in the profile.

    This list includes ordinary words that start a sentence ("Requirements"); that's harmless because
    the CV is searched case-sensitively and CV lines don't use those words with a capital.
    """
    known = f" {normalize(profile.all_text())} "
    company_words = set(normalize(company).split())
    terms = set()
    for m in _WORD.finditer(posting):
        word = m.group(1).strip("./-")
        if len(word) < 2 or not _looks_technical(word):
            continue
        n = normalize(word)
        if not n or n in _COMMON or n in company_words or f" {n} " in known:
            continue
        terms.add(word)
    return terms


def _contains_word(text: str, term: str) -> bool:
    return re.search(rf"(?<![\w]){re.escape(term)}(?![\w])", text) is not None


def rule_check(cv: TailoredCV, profile: Profile, lang: str, posting: str, company: str) -> list[FactIssue]:
    issues: list[FactIssue] = []
    profile_text = profile.all_text()
    profile_numbers = _digits(profile_text)
    profile_urls = set(re.findall(r"https?://[^)\s\"']+", profile_text))
    used: set[str] = set()

    for section, entries in (("experience", cv.experience), ("projects", cv.projects)):
        for entry in entries:
            source_entry = profile.entry(entry.entry_id)
            if source_entry is None:
                issues.append(FactIssue(where=section, claim=entry.entry_id, problem="unknown entry id"))
                continue
            own_ids = {b.id for b in source_entry.bullets}
            for b in entry.bullets:
                where = f"bullet {b.source_id}"
                src = profile.bullet(b.source_id)
                if src is None or b.source_id not in own_ids:
                    issues.append(FactIssue(where=where, claim=b.text, problem=f"source_id is not a bullet of {entry.entry_id}"))
                    continue
                if b.source_id in used:
                    issues.append(FactIssue(where=where, claim=b.text, problem="same source bullet used twice"))
                used.add(b.source_id)
                source_text = f"{src.en} {src.tr or ''}"
                extra_numbers = _digits(b.text) - _digits(source_text)
                if extra_numbers:
                    issues.append(FactIssue(where=where, claim=", ".join(sorted(extra_numbers)), problem="number not in the source bullet"))
                for _, url in _LINK.findall(b.text):
                    if url not in source_text:
                        issues.append(FactIssue(where=where, claim=url, problem="link not in the source bullet"))

    known_items = {normalize(i) for g in profile.skills for lang_items in g.items.values() for i in lang_items}
    group_ids = {g.id for g in profile.skills}
    for line in cv.skills:
        if line.group_id not in group_ids:
            issues.append(FactIssue(where="skills", claim=line.group_id, problem="unknown skill group"))
        for item in line.items:
            if normalize(item) not in known_items:
                issues.append(FactIssue(where="skills", claim=item, problem="skill not in the profile"))

    for where, text in (("headline", cv.headline), ("summary", cv.summary), ("cover letter", cv.cover_letter)):
        extra = _digits(text) - profile_numbers - _digits(posting)
        if extra:
            issues.append(FactIssue(where=where, claim=", ".join(sorted(extra)), problem="number not in the profile"))
        for url in re.findall(r"https?://[^)\s]+", text):
            if url not in profile_urls:
                issues.append(FactIssue(where=where, claim=url, problem="link not in the profile"))

    # A term from the posting that the profile never mentions must not appear on the CV itself.
    cv_text = "\n".join([cv.headline, cv.summary] + [b.text for e in cv.experience + cv.projects for b in e.bullets])
    for term in sorted(posting_only_terms(posting, profile, company)):
        if _contains_word(cv_text, term):
            issues.append(FactIssue(where="CV", claim=term, problem="taken from the posting; the profile doesn't show it"))
    return issues


def _documents_for_check(cv: TailoredCV, profile: Profile, lang: str) -> str:
    lines = [f"HEADLINE: {cv.headline}", f"SUMMARY: {cv.summary}", ""]
    for entry in cv.experience + cv.projects:
        src_entry = profile.entry(entry.entry_id)
        lines.append(f"ENTRY {entry.entry_id}: {src_entry.title.get(lang) if src_entry else '?'}")
        for b in entry.bullets:
            src = profile.bullet(b.source_id)
            lines.append(f"  - bullet {b.source_id}: {b.text}")
            lines.append(f"      source: {src.get(lang) if src else '(no such bullet)'}")
    lines.append("SKILLS: " + " | ".join(f"{s.group_id}: {', '.join(s.items)}" for s in cv.skills))
    lines += ["", "COVER LETTER:", cv.cover_letter]
    return "\n".join(lines)


# --- orchestration -----------------------------------------------------------


@dataclass
class TailorResult:
    cv: TailoredCV
    language: str
    issues: list[FactIssue] = field(default_factory=list)  # still unresolved after the repair pass
    repaired: bool = False


def choose_language(posting_language: str | None, description: str) -> str:
    if posting_language in ("tr", "en"):
        return posting_language
    turkish_chars = sum(description.count(c) for c in "çğışöüÇĞİŞÖÜ")
    return "tr" if turkish_chars > 20 else "en"


def tailor(
    llm: LLM,
    profile: Profile,
    *,
    title: str,
    company: str,
    location: str,
    description: str,
    language: str,
    model: str,
    effort: str = "medium",
    check_model: str = "claude-haiku-5-5",
    today: str | None = None,
) -> TailorResult:
    profile_text = render_profile(profile, with_ids=True, langs=(language,))
    system = TAILOR_INSTRUCTIONS.format(language_name=LANGUAGE_NAMES[language], profile=profile_text)
    posting = _posting_block(title, company, location, description, today or date.today().isoformat())
    task = f"{posting}\n\nTailor the CV and write the cover letter for this posting."

    cv = _in_profile_order(llm.parse(purpose="tailor", model=model, system=system, user=task, schema=TailoredCV,
                                     max_tokens=16000, effort=effort), profile)
    issues = _check(llm, cv, profile, language, description, company, profile_text, check_model)
    if not issues:
        return TailorResult(cv=cv, language=language)

    log.info("Fact-check flagged %d issue(s); asking for a repair", len(issues))
    repair = (
        f"{task}\n\nYour previous draft:\n<draft>\n{cv.model_dump_json(indent=1)}\n</draft>\n\n"
        "A fact-check found these problems. Fix each one by removing or rewording the claim so the profile "
        "supports it; keep everything else as it is.\n<issues>\n"
        + json.dumps([i.model_dump() for i in issues], ensure_ascii=False, indent=1)
        + "\n</issues>"
    )
    cv = _in_profile_order(llm.parse(purpose="tailor_fix", model=model, system=system, user=repair, schema=TailoredCV,
                                     max_tokens=16000, effort=effort), profile)
    remaining = _check(llm, cv, profile, language, description, company, profile_text, check_model)
    return TailorResult(cv=cv, language=language, issues=remaining, repaired=True)


def _in_profile_order(cv: TailoredCV, profile: Profile) -> TailoredCV:
    """Jobs stay reverse-chronological (as in the profile) whatever the model chose; recruiters expect it."""
    order = {e.id: i for i, e in enumerate(profile.experience)}
    cv.experience.sort(key=lambda e: order.get(e.entry_id, len(order)))
    return cv


def _check(llm: LLM, cv: TailoredCV, profile: Profile, lang: str, description: str, company: str,
           profile_text: str, check_model: str) -> list[FactIssue]:
    issues = rule_check(cv, profile, lang, description, company)
    verdict = llm.parse(
        purpose="factcheck", model=check_model,
        system=CHECK_INSTRUCTIONS.format(profile=profile_text),
        user=f"<documents>\n{_documents_for_check(cv, profile, lang)}\n</documents>",
        schema=FactCheck, max_tokens=4000, effort="medium",
    )
    return issues + verdict.issues
