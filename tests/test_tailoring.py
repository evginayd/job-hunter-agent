from conftest import FakeLLM, FakeTelegram, make_score

import pytest

from jobhunter.applications import ApplicationService, ascii_slug
from jobhunter.models import Job, JobStatus
from jobhunter.profile import load_profile
from jobhunter.render import find_browser, html_to_pdf, inline, render_html, trim_one_bullet, PdfError
from jobhunter.tailoring import (
    FactCheck, FactIssue, SkillLine, TailoredBullet, TailoredCV, TailoredEntry, posting_only_terms, rule_check, tailor,
)
from jobhunter.telegram import Event, handle_updates

POSTING = """We are hiring a Backend Engineer.
Requirements:
- Python and FastAPI experience
- Kubernetes and AWS in production
You will work with PostgreSQL."""


def good_cv(**overrides) -> TailoredCV:
    data = dict(
        headline="Junior Software Engineer | Backend",
        summary="Computer Engineering graduate who builds backend services with Python and FastAPI.",
        sections_order="experience_first",
        experience=[TailoredEntry(entry_id="example_intern", bullets=[
            TailoredBullet(source_id="example_intern.api", text="Built REST endpoints with FastAPI and PostgreSQL, covered by 20 pytest tests."),
        ])],
        projects=[TailoredEntry(entry_id="notes", bullets=[
            TailoredBullet(source_id="notes.rag", text="Semantic search over notes with a small RAG pipeline."),
        ])],
        skills=[SkillLine(group_id="backend", items=["Python", "FastAPI", "PostgreSQL"])],
        cover_letter="Dear Hiring Team,\n\nI built FastAPI endpoints...\n\nDeniz Yılmaz",
        notes_tr="Backend vurgulandı.",
        gaps_tr=["Kubernetes"],
    )
    data.update(overrides)
    return TailoredCV.model_validate(data)


@pytest.fixture
def profile(settings):
    return load_profile(settings)  # the example profile (no data/profile.yaml in tmp)


# --- rule checks ----------------------------------------------------------------

def test_clean_cv_passes_rule_check(profile):
    assert rule_check(good_cv(), profile, "en", POSTING, "Acme") == []


def test_rule_check_catches_invented_facts(profile):
    cv = good_cv(
        experience=[TailoredEntry(entry_id="example_intern", bullets=[
            TailoredBullet(source_id="example_intern.api", text="Built 40 REST endpoints on Kubernetes, covered by 20 tests."),
            TailoredBullet(source_id="notes.rag", text="Wrong entry for this bullet."),
        ])],
        skills=[SkillLine(group_id="backend", items=["Python", "AWS"])],
        summary="Graduate with 3 years of experience.",
    )
    problems = {(i.where, i.problem) for i in rule_check(cv, profile, "en", POSTING, "Acme")}
    assert ("bullet example_intern.api", "number not in the source bullet") in problems
    assert ("bullet notes.rag", "source_id is not a bullet of example_intern") in problems
    assert ("skills", "skill not in the profile") in problems
    assert ("summary", "number not in the profile") in problems
    assert ("CV", "taken from the posting; the profile doesn't show it") in problems


def test_posting_only_terms_skip_profile_terms_and_function_words(profile):
    terms = posting_only_terms(POSTING, profile, "Acme")
    assert {"Kubernetes", "AWS"} <= terms
    assert not {"Python", "FastAPI", "PostgreSQL", "We", "You", "Backend"} & terms


def test_sentence_start_words_do_not_flag_ordinary_cv_text(profile):
    cv = good_cv(summary="Graduate who meets the requirements with Python.")  # "Requirements" capitalised in posting
    assert rule_check(cv, profile, "en", POSTING, "Acme") == []


# --- tailoring flow ---------------------------------------------------------------

def test_tailor_repairs_once_when_checks_fail(profile):
    bad = good_cv(summary="Backend engineer experienced with Kubernetes.")
    drafts = iter([bad, good_cv()])
    llm = FakeLLM({
        "tailor": lambda kw: next(drafts),
        "tailor_fix": lambda kw: next(drafts),
        "factcheck": FactCheck(issues=[]),
    })
    result = tailor(llm, profile, title="Backend Engineer", company="Acme", location="Istanbul",
                    description=POSTING, language="en", model="m")
    assert [c["purpose"] for c in llm.calls] == ["tailor", "factcheck", "tailor_fix", "factcheck"]
    assert result.repaired and result.issues == []
    assert "Kubernetes" in llm.calls[2]["user"]  # the issue was passed to the repair call
    assert "deniz@example.com" not in llm.calls[0]["system"]  # contact details never go to the LLM
    assert "[example_intern.api]" in llm.calls[0]["system"]
    assert "Today's date: " in llm.calls[0]["user"]  # so "graduated" vs "will graduate" is right


def test_experience_keeps_profile_order(profile, settings):
    import yaml
    data = yaml.safe_load(settings.example_profile_path.read_text(encoding="utf-8"))
    data["experience"].append({"id": "older", "title": "Older Intern", "dates": "2024",
                               "bullets": [{"id": "older.x", "en": "Did a thing."}]})
    from jobhunter.profile import Profile
    two_jobs = Profile.model_validate(data)
    swapped = good_cv(experience=[
        TailoredEntry(entry_id="older", bullets=[TailoredBullet(source_id="older.x", text="Did a thing.")]),
        good_cv().experience[0],
    ])
    llm = FakeLLM({"tailor": swapped, "factcheck": FactCheck(issues=[])})
    result = tailor(llm, two_jobs, title="t", company="c", location="", description=POSTING, language="en", model="m")
    assert [e.entry_id for e in result.cv.experience] == ["example_intern", "older"]


def test_tailor_reports_issues_left_after_repair(profile):
    llm = FakeLLM({
        "tailor": good_cv(), "tailor_fix": good_cv(),
        "factcheck": FactCheck(issues=[FactIssue(where="cover letter", claim="led a team", problem="not in profile")]),
    })
    result = tailor(llm, profile, title="t", company="c", location="", description=POSTING, language="en", model="m")
    assert result.repaired and [i.claim for i in result.issues] == ["led a team"]


# --- rendering ----------------------------------------------------------------------

def test_inline_markup_is_escaped_and_linked():
    out = inline("Built [**App**](https://example.com/a?b=1&c=2) <script>")
    assert '<a href="https://example.com/a?b=1&amp;c=2"><b>App</b></a>' in out
    assert "<script>" not in out


def test_render_html_language_and_order(profile):
    html_tr = render_html(profile, good_cv(sections_order="projects_first"), "tr", None)
    assert "Profesyonel Özet" in html_tr and html_tr.index("Projeler") < html_tr.index("Deneyim")
    assert "Yazılım Mühendisliği Stajyeri" in html_tr  # entry titles come from the profile, in Turkish
    assert "deniz@example.com" in html_tr  # contact details are on the CV itself


def test_trim_drops_projects_before_experience():
    cv = good_cv()
    cv.projects[0].bullets.append(TailoredBullet(source_id="x", text="extra"))
    assert trim_one_bullet(cv) == "x"
    assert trim_one_bullet(cv) is None  # one bullet each and one project left: nothing more to drop


def test_real_pdf_fits_one_page(profile, tmp_path):
    try:
        browser = find_browser()
    except PdfError:
        pytest.skip("no Edge/Chrome on this machine")
    html_path = tmp_path / "cv.html"
    html_path.write_text(render_html(profile, good_cv(), "en", None), encoding="utf-8")
    assert html_to_pdf(html_path, tmp_path / "cv.pdf", browser) == 1


def test_long_headline_stays_clear_of_the_photo(profile, tmp_path):
    from pypdf import PdfReader

    try:
        browser = find_browser()
    except PdfError:
        pytest.skip("no Edge/Chrome on this machine")
    photo = tmp_path / "photo.svg"
    photo.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80"><rect width="80" height="80"/></svg>')
    cv = good_cv()
    cv.headline = "Software Engineer | Full-Stack Web and Mobile Applications (React, FastAPI, .NET) and more"
    html_path = tmp_path / "cv.html"
    html_path.write_text(render_html(profile, cv, "en", photo.as_uri()), encoding="utf-8")
    assert html_to_pdf(html_path, tmp_path / "cv.pdf", browser) == 1

    page = PdfReader(str(tmp_path / "cv.pdf")).pages[0]
    starts = []

    def visit(text, cm, tm, font, size):
        if text.strip():
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            starts.append((x, y, text))

    page.extract_text(visitor_text=visit)
    photo_right, photo_bottom = 42.7 + 79.5, float(page.mediabox.height) - 31.5 - 79.5
    beside = [s for s in starts if s[1] > photo_bottom]
    assert any("Software" in text for _, _, text in beside)
    assert all(x > photo_right for x, _, _ in beside), beside


# --- Telegram flow after 👍 ------------------------------------------------------------

@pytest.fixture
def service(settings, db, monkeypatch):
    def fake_render(profile, cv, lang, out_dir, filename, photo, browser):
        out_dir.mkdir(parents=True, exist_ok=True)
        pdf = out_dir / filename
        pdf.write_bytes(b"%PDF-1.4 fake")
        return pdf, []

    monkeypatch.setattr("jobhunter.applications.render_pdf", fake_render)
    monkeypatch.setattr("jobhunter.applications.find_browser", lambda configured=None: "browser")
    llm = FakeLLM({"tailor": good_cv(), "factcheck": FactCheck(issues=[])})
    return ApplicationService(settings, db, llm, FakeTelegram())


def add_job(db, description: str = "") -> int:
    job_id, _ = db.upsert_job(Job(source="test", external_id="1", title="Backend Engineer", company="Acme A.Ş.",
                                  location="Istanbul", url="https://example.com/job", description=description))
    db.save_score(job_id, make_score(75, posting_language="en"))
    db.set_status(job_id, JobStatus.INTERESTED)
    return job_id


def test_thumbs_up_with_full_posting_delivers_documents(service, db):
    job_id = add_job(db, POSTING)
    service.handle([Event(kind="button", action="int", job_id=job_id)])
    tg = service.telegram
    assert "[document Deniz_Yilmaz_CV_Acme_A_S.pdf]" in tg.texts()
    assert "Ön yazı" in tg.texts() and "Dear Hiring Team" in tg.texts()
    assert db.get_job(job_id)["status"] == JobStatus.READY.value
    app = db.get_application(job_id)
    assert app["state"] == "ready" and app["language"] == "en"
    last_buttons = tg.sent[-1][1]
    assert {"text": "✅ Başvurdum", "callback_data": f"applied:{job_id}"} in last_buttons[0]


def test_title_only_job_asks_for_posting_then_uses_reply(service, db):
    job_id = add_job(db)
    service.handle([Event(kind="button", action="int", job_id=job_id)])
    assert "sadece başlığı var" in service.telegram.texts()
    assert db.get_application(job_id)["state"] == "awaiting_description"
    ask_id = len(service.telegram.sent)  # FakeTelegram message ids are 1-based positions

    service.handle([Event(kind="text", text="too short", reply_to=ask_id)])
    assert "çok kısa" in service.telegram.sent[-1][0]

    service.handle([Event(kind="text", text=POSTING * 3, reply_to=ask_id)])
    assert db.get_job(job_id)["description"].startswith("We are hiring")
    assert db.get_application(job_id)["state"] == "ready"


def test_daily_limit_defers_tailoring(service, db):
    service.cfg = {"max_per_day": 0}
    job_id = add_job(db, POSTING)
    service.handle([Event(kind="button", action="int", job_id=job_id)])
    assert "sınırına ulaşıldı" in service.telegram.texts()
    assert db.get_application(job_id) is None and [r["id"] for r in db.jobs_to_tailor()] == [job_id]


def test_applied_button_records_status(db):
    job_id = add_job(db, POSTING)
    tg = FakeTelegram(updates=[{"update_id": 1, "callback_query": {
        "id": "a", "data": f"applied:{job_id}", "message": {"chat": {"id": 42}, "message_id": 5}}}])
    events = handle_updates(tg, db)
    assert events == [Event(kind="button", action="applied", job_id=job_id)]
    assert db.get_job(job_id)["status"] == JobStatus.APPLIED.value


def test_ascii_slug_handles_turkish():
    assert ascii_slug("Evgin Aydın") == "Evgin_Aydin" and ascii_slug("İş Bankası A.Ş.") == "Is_Bankasi_A_S"
