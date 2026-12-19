from conftest import FakeLLM, FakeTelegram, make_score

from jobhunter.models import Job, JobStatus
from jobhunter.pipeline import Pipeline
from jobhunter.sources import linkedin

PAGE = """<html><body>
<h2 class="top-card-layout__title">Backend Engineer</h2>
<div class="show-more-less-html__markup">We are hiring.<br>Requirements:<ul><li>5+ years Java</li></ul></div>
<ul class="description__job-criteria-list">
 <li class="description__job-criteria-item"><h3 class="description__job-criteria-subheader">Kıdem düzeyi</h3>
   <span class="description__job-criteria-text">Orta-Üst Düzey Yönetici</span></li>
 <li class="description__job-criteria-item"><h3 class="description__job-criteria-subheader">İstihdam türü</h3>
   <span class="description__job-criteria-text">Tam Zamanlı</span></li>
</ul></body></html>"""


def add_linkedin_job(db, title="Backend Engineer", ext="4492611998", status=JobStatus.CANDIDATE) -> int:
    job_id, _ = db.upsert_job(Job(source="gmail:linkedin", external_id=ext, title=title, company="Acme",
                                  location="İstanbul", url=f"https://www.linkedin.com/jobs/view/{ext}/"))
    db.set_status(job_id, status)
    return job_id


def test_parse_posting_keeps_seniority_and_description():
    text = linkedin.parse_posting(PAGE)
    assert text.startswith("Kıdem düzeyi: Orta-Üst Düzey Yönetici\nİstihdam türü: Tam Zamanlı\n\n")
    assert "5+ years Java" in text and "We are hiring." in text
    assert linkedin.parse_posting("<html>login wall</html>") == ""


def test_only_linkedin_job_ids_are_read():
    assert linkedin.is_linkedin_job("gmail:linkedin", "4492611998")
    assert not linkedin.is_linkedin_job("gmail:linkedin", "a1b2c3d4e5f6a7b8")  # hashed URL, not a job id
    assert not linkedin.is_linkedin_job("gmail:indeed", "4492611998")


def test_descriptions_are_read_before_scoring(db, settings, monkeypatch):
    job_id = add_linkedin_job(db)
    monkeypatch.setattr(linkedin, "fetch_many", lambda ids, **kw: {i: "Kıdem düzeyi: Giriş düzeyi\n\nPython" for i in ids})
    seen = {}

    def score(kw):
        seen["user"] = kw["user"]
        return make_score(70)

    Pipeline(settings, db, llm=FakeLLM({"score": score})).enrich_candidates()
    assert "Giriş düzeyi" in db.get_job(job_id)["description"]


def test_blocked_linkedin_stops_and_leaves_title(db, settings, monkeypatch):
    calls = []

    class Client:
        def __init__(self, *a, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass

    def fake_fetch(client, job_id):
        calls.append(job_id)
        raise linkedin.LinkedInBlocked("HTTP 429")

    monkeypatch.setattr(linkedin.httpx, "Client", Client)
    monkeypatch.setattr(linkedin, "fetch_description", fake_fetch)
    assert linkedin.fetch_many(["1111111", "2222222"], pause=(0, 0)) == {}
    assert calls == ["1111111"]  # stopped at the first refusal


def test_title_only_jobs_reach_the_digest_only_with_a_junior_title(db, settings):
    senior = add_linkedin_job(db, title="Backend Engineer", ext="1000001", status=JobStatus.SCORED)
    junior = add_linkedin_job(db, title="Junior Backend Developer", ext="1000002", status=JobStatus.SCORED)
    for jid in (senior, junior):
        db.save_score(jid, make_score(65, info_level="title_only"))
    tg = FakeTelegram()
    Pipeline(settings, db, llm=FakeLLM(), telegram=tg).digest()
    assert "Junior Backend Developer" in tg.texts()
    assert "\nBackend Engineer" not in tg.texts() and "<b>Backend Engineer</b>" not in tg.texts()


def test_thumbs_up_on_linkedin_job_reads_the_page_instead_of_asking(db, settings, monkeypatch):
    from jobhunter.applications import ApplicationService

    job_id = add_linkedin_job(db, status=JobStatus.INTERESTED)
    monkeypatch.setattr(linkedin, "fetch_many", lambda ids, **kw: {i: "Long posting text " * 20 for i in ids})
    service = ApplicationService(settings, db, FakeLLM(), FakeTelegram())
    prepared = []
    monkeypatch.setattr(service, "prepare", lambda jid: prepared.append(jid))
    service.on_interested(job_id)
    assert prepared == [job_id]
    assert db.get_job(job_id)["description"].startswith("Long posting text")
