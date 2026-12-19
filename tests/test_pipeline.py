from conftest import FakeLLM, FakeTelegram, make_score

from jobhunter.llm import LLMError
from jobhunter.models import Job, JobStatus
from jobhunter.pipeline import Pipeline
from jobhunter.telegram import handle_updates


def job(title, company="Acme", location="Istanbul", description="", source="lever:acme", url=None):
    return Job(source=source, external_id=title, title=title, company=company, location=location,
               url=url or f"https://x/{title}", description=description)


def test_upsert_dedupes_and_keeps_richer_source(db):
    _, new1 = db.upsert_job(job("Backend Developer", source="gmail:linkedin", url="https://linkedin/1"))
    job_id, new2 = db.upsert_job(job("Backend Developer", company="Acme A.Ş.", description="Full text", url="https://ats/1"))
    assert (new1, new2) == (True, False)
    row = db.get_job(job_id)
    assert (row["description"], row["url"], row["source"]) == ("Full text", "https://ats/1", "lever:acme")


def test_full_pipeline_scores_and_sends_digest(db, settings):
    for j in [job("Software Engineer (New Grad)"), job("Junior AI Engineer"), job("Senior Backend Engineer"),
              job("Sales Specialist"), job("Backend Developer", location="Berlin, Germany")]:
        db.upsert_job(j)

    scores = {"Software Engineer (New Grad)": 88, "Junior AI Engineer": 40}
    llm = FakeLLM({"score": lambda kw: make_score(scores[kw["user"].splitlines()[0].removeprefix("Title: ")])})
    tg = FakeTelegram()
    report = Pipeline(settings, db, llm=llm, telegram=tg).run(use_ats=False, use_gmail=False)

    assert report.filtered_out == 3 and report.scored == 2
    # The profile (not contact details) is in the cached system prompt.
    assert "YILMAZ" in llm.calls[0]["system"] and "deniz@example.com" not in llm.calls[0]["system"]
    # Header + only the job above min_score (60).
    assert len(tg.sent) == 2 and "Software Engineer (New Grad)" in tg.sent[1][0]
    assert report.digest_sent == 1

    # A second run must not re-send the same job.
    tg2 = FakeTelegram()
    Pipeline(settings, db, llm=llm, telegram=tg2).run(use_ats=False, use_gmail=False)
    assert len(tg2.sent) == 1  # nothing new: only the short "checked, nothing new" note
    assert "Günlük kontrol tamam" in tg2.sent[0][0] and "yeni ilan yok" in tg2.sent[0][0]


def test_scoring_failure_does_not_block_other_jobs(db, settings):
    db.upsert_job(job("Software Engineer A"))
    db.upsert_job(job("Software Engineer B"))

    def flaky(kw):
        if "Engineer A" in kw["user"]:
            raise LLMError("declined")
        return make_score(70)

    p = Pipeline(settings, db, llm=FakeLLM({"score": flaky}), telegram=None)
    p.prefilter_new()
    p.score_candidates()
    assert p.report.scored == 1
    assert db.status_counts() == {"filtered_out": 1, "scored": 1}


def test_button_presses_update_status_and_ignore_strangers(db):
    job_id, _ = db.upsert_job(job("Software Engineer"))
    other_id, _ = db.upsert_job(job("Backend Developer"))
    updates = [
        {"update_id": 10, "callback_query": {"id": "a", "data": f"int:{job_id}", "message": {"chat": {"id": 42}, "message_id": 1}}},
        {"update_id": 11, "callback_query": {"id": "b", "data": f"skip:{other_id}", "message": {"chat": {"id": 999}, "message_id": 2}}},
    ]
    tg = FakeTelegram(chat_id="42", updates=updates)
    assert len(handle_updates(tg, db)) == 1
    assert db.get_job(job_id)["status"] == JobStatus.INTERESTED.value
    assert db.get_job(other_id)["status"] == JobStatus.NEW.value
    assert db.get_meta("telegram_offset") == "12"
    assert handle_updates(tg, db) == []  # already consumed


def test_title_only_jobs_use_their_own_digest_threshold(db):
    full_id, _ = db.upsert_job(job("Software Engineer", description="Full description"))
    title_id, _ = db.upsert_job(job("Backend Developer"))
    low_id, _ = db.upsert_job(job("Python Developer"))
    db.save_score(full_id, make_score(55))                            # below 60: out
    db.save_score(title_id, make_score(50, info_level="title_only"))  # above 45: in
    db.save_score(low_id, make_score(40, info_level="title_only"))    # below 45: out
    rows = db.digest_candidates(min_score=60, limit=10, min_score_title_only=45)
    assert [r["id"] for r in rows] == [title_id]


def test_scoring_effort_comes_from_settings(db, settings):
    db.upsert_job(job("Software Engineer"))
    llm = FakeLLM({"score": make_score(70)})
    settings.prefs["scoring"]["effort"] = "high"
    p = Pipeline(settings, db, llm=llm, telegram=None)
    p.prefilter_new()
    p.score_candidates()
    assert llm.calls[0]["effort"] == "high"


def test_expired_gmail_permission_sends_a_telegram_alert(db, settings, monkeypatch):
    from jobhunter.sources import gmail_alerts

    def expired(*args, **kwargs):
        raise gmail_alerts.GmailAuthExpired("invalid_grant")

    monkeypatch.setattr(gmail_alerts, "fetch_alert_emails", expired)
    tg = FakeTelegram()
    report = Pipeline(settings, db, llm=FakeLLM(), telegram=tg).run(use_ats=False)
    assert "gmail: izin süresi doldu" in report.errors
    assert len(tg.sent) == 1 and "gmail-auth" in tg.sent[0][0]


def test_quiet_day_note_is_skipped_when_something_was_sent(db, settings):
    from jobhunter.pipeline import Pipeline

    tg = FakeTelegram()
    p = Pipeline(settings, db, llm=FakeLLM(), telegram=tg)
    p.report.replies = 1
    p.quiet_day_note()
    assert tg.sent == []
    Pipeline(settings, db, llm=FakeLLM(), telegram=None).quiet_day_note()  # no Telegram: no crash


def test_unreachable_telegram_is_reported_so_the_bot_can_back_off(db, settings):
    class Offline(FakeTelegram):
        def call(self, method, **params):
            raise OSError("getaddrinfo failed")

    assert Pipeline(settings, db, llm=FakeLLM(), telegram=Offline()).sync_decisions() == -1



def test_daily_run_is_due_once_after_the_set_time(db, settings):
    from datetime import datetime

    from jobhunter.cli import daily_run_due

    assert not daily_run_due(settings, db, datetime(2026, 12, 19, 9, 30))   # too early
    assert daily_run_due(settings, db, datetime(2026, 12, 19, 13, 5))       # PC turned on late
    db.set_meta("last_daily_run", "2026-12-19")
    assert not daily_run_due(settings, db, datetime(2026, 12, 19, 15, 0))   # already ran today
    assert daily_run_due(settings, db, datetime(2026, 12, 20, 11, 0))       # next day
