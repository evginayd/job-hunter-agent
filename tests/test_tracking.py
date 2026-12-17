from conftest import FakeLLM, FakeTelegram

import pytest

from jobhunter.models import Job, JobStatus
from jobhunter.sources.gmail_alerts import AlertEmail, parse_message
from jobhunter.telegram import handle_updates
from jobhunter.tracking import EmailClassification, ReplyTracker, looks_like_hiring, next_status


def email(subject="Your application", body="Thanks for applying.", sender="Acme <jobs@acme.com>", mid="m1") -> AlertEmail:
    return AlertEmail(message_id=mid, sender=sender, subject=subject, html="", text=body,
                      thread_id=f"t-{mid}", received_at="2026-12-17T09:00:00+00:00")


def classification(**overrides) -> EmailClassification:
    data = dict(related=True, kind="interview", company="Acme", job_title="Backend Engineer", job_ref=None,
                summary_tr="Mülakata davet edildin.", action_tr="Uygun saatlerini yanıtla.", deadline="2026-12-19")
    data.update(overrides)
    return EmailClassification.model_validate(data)


def add_job(db, title="Backend Engineer", company="Acme A.Ş.", status=JobStatus.APPLIED) -> int:
    job_id, _ = db.upsert_job(Job(source="greenhouse:acme", external_id=title, title=title, company=company,
                                  url="https://acme.example/jobs/1"))
    db.set_status(job_id, status)
    return job_id


@pytest.fixture
def tg():
    return FakeTelegram()


def tracker(settings, db, llm, tg=None) -> ReplyTracker:
    return ReplyTracker(settings, db, llm, tg)


# --- the local pre-check ------------------------------------------------------------

def test_only_hiring_looking_emails_go_to_the_model(settings, db):
    llm = FakeLLM({"track_reply": classification()})
    t = tracker(settings, db, llm)
    assert t.process(email(subject="Hafta sonu planı", body="Cumartesi buluşalım mı?", sender="Ali <ali@gmail.com>")) is None
    assert llm.calls == []
    assert db.email_tracked("m1")  # remembered, not read again


def test_pre_check_matches_turkish_words_and_company_names():
    assert looks_like_hiring(email(subject="Başvurunuz hakkında", body="", sender="x@y.com"), [])
    assert looks_like_hiring(email(subject="MÜLAKAT", body="", sender="x@y.com"), [])
    assert looks_like_hiring(email(subject="Hello", body="Greetings from Cypher Games", sender="x@y.com"), ["cypher games"])
    assert not looks_like_hiring(email(subject="Fatura", body="Ödemeniz alındı", sender="x@y.com"), ["cypher games"])


# --- matching and status ------------------------------------------------------------

def test_interview_email_moves_matched_application_and_notifies(settings, db, tg):
    job_id = add_job(db)
    llm = FakeLLM({"track_reply": lambda kw: classification(job_ref=job_id)})
    replies = tracker(settings, db, llm, tg).run_on([email()])
    assert db.get_job(job_id)["status"] == "interview"
    assert replies[0].new_status == "interview"
    text, buttons = tg.sent[0]
    assert "Mülakat daveti" in text and "19.12.2026" in text and "Uygun saatlerini" in text
    assert buttons[0][0]["url"].endswith("#all/t-m1")
    assert f"[J{job_id}] Backend Engineer — Acme A.Ş." in llm.calls[0]["user"]


def test_later_email_never_moves_status_back():
    assert next_status("interview", "confirmation") is None
    assert next_status("interview", "assessment") is None
    assert next_status("applied", "rejection") == JobStatus.REJECTED
    assert next_status("offer", "rejection") is None
    assert next_status("ready", "viewed") == JobStatus.APPLIED
    assert next_status("applied", "outreach") is None


def test_unknown_reference_falls_back_to_the_only_job_at_that_company(settings, db):
    job_id = add_job(db, company="Acme A.Ş.")
    llm = FakeLLM({"track_reply": classification(kind="rejection", job_ref=999, job_title="")})
    tracker(settings, db, llm).run_on([email()])
    assert db.get_job(job_id)["status"] == "rejected"


def test_application_made_elsewhere_is_added_to_tracking(settings, db):
    """E.g. LinkedIn Easy Apply: the confirmation email creates the record."""
    llm = FakeLLM({"track_reply": classification(kind="confirmation", company="Globex", job_title="AI Engineer")})
    replies = tracker(settings, db, llm).run_on([email(sender="LinkedIn <jobs-noreply@linkedin.com>")])
    job = db.get_job(replies[0].job_id)
    assert (job["title"], job["company"], job["status"], job["source"]) == ("AI Engineer", "Globex", "applied", "gmail:reply")
    assert job["decided_at"] == "2026-12-17T09:00:00+00:00"  # when the email came, not when it was read


def test_program_without_company_is_labelled_with_the_site(settings, db):
    llm = FakeLLM({"track_reply": classification(kind="confirmation", company="", job_title="Future Lions Program")})
    replies = tracker(settings, db, llm).run_on([email(sender="Coderspace <noreply@mail.coderspace.io>")])
    assert db.get_job(replies[0].job_id)["company"] == "Coderspace"


def test_job_seen_in_digest_is_matched_by_title_and_company(settings, db):
    job_id = add_job(db, title="AI Engineer", company="Globex", status=JobStatus.SCORED)
    llm = FakeLLM({"track_reply": classification(kind="confirmation", company="Globex", job_title="AI Engineer")})
    tracker(settings, db, llm).run_on([email()])
    assert db.get_job(job_id)["status"] == "applied"


def test_unrelated_and_outreach_emails(settings, db, tg):
    llm = FakeLLM({"track_reply": lambda kw: (
        classification(related=False, kind="other") if "Newsletter" in kw["user"]
        else classification(kind="outreach", company="Initech", job_title="Python Developer"))})
    replies = tracker(settings, db, llm, tg).run_on([
        email(subject="Newsletter: hiring trends", mid="a"), email(subject="Python Developer position", mid="b"),
    ])
    assert [r.kind for r in replies] == ["outreach"]
    assert replies[0].job_id is None  # a recruiter writing first is not an application
    assert "İşe alımcı" in tg.texts()


def test_confirmations_are_batched_into_one_quiet_message(settings, db, tg):
    llm = FakeLLM({"track_reply": lambda kw: classification(
        kind="confirmation", company="Acme" if "Acme" in kw["user"] else "Globex", job_title="Engineer")})
    tracker(settings, db, llm, tg).run_on([email(mid="a"), email(sender="Globex <hr@globex.com>", mid="b")])
    assert len(tg.sent) == 1
    assert "Başvuru güncellemeleri" in tg.sent[0][0]


def test_alert_emails_and_seen_emails_are_skipped(settings, db, monkeypatch):
    db.mark_email_processed("alert", 5)
    db.save_email_event("seen", False)
    asked = []

    def fake_fetch(secrets_dir, query, max_messages, skip):
        asked.extend(mid for mid in ("alert", "seen", "new") if not skip(mid))
        return []

    monkeypatch.setattr("jobhunter.sources.gmail_alerts.fetch_emails", fake_fetch)
    tracker(settings, db, FakeLLM()).run()
    assert asked == ["new"]


# --- Telegram -------------------------------------------------------------------------

def test_applied_button_does_not_undo_an_interview(db):
    job_id = add_job(db, status=JobStatus.INTERVIEW)
    tg = FakeTelegram(updates=[{"update_id": 1, "callback_query": {
        "id": "c", "data": f"applied:{job_id}", "message": {"message_id": 5, "chat": {"id": 42}}}}])
    handle_updates(tg, db)
    assert db.get_job(job_id)["status"] == "interview"


def test_commands_become_events(db):
    tg = FakeTelegram(updates=[{"update_id": 1, "message": {"chat": {"id": 42}, "text": "/basvurular@my_bot"}}])
    events = handle_updates(tg, db)
    assert (events[0].kind, events[0].text) == ("command", "/basvurular")


def test_status_report_groups_by_stage(settings, db):
    add_job(db, title="AI Engineer", status=JobStatus.INTERVIEW)
    add_job(db, title="Backend Dev", status=JobStatus.APPLIED)
    add_job(db, title="Mobile Dev", status=JobStatus.REJECTED)
    report = tracker(settings, db, None).status_report()
    assert report.index("Mülakat") < report.index("Başvuruldu") < report.index("Olumsuz")
    assert "(2 aktif)" in report


def test_parse_message_keeps_thread_and_date():
    msg = {"id": "m", "threadId": "t", "internalDate": "1765962000000",
           "payload": {"headers": [{"name": "Subject", "value": "Hi"}], "mimeType": "text/plain",
                       "body": {"data": "SGk"}}}
    parsed = parse_message(msg)
    assert parsed.thread_id == "t" and parsed.received_at.startswith("2025-12-17")
