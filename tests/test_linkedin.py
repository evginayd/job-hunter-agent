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
    monkeypatch.setattr(linkedin, "fetch_many", lambda ids, **kw: {i: linkedin.Posting("Kıdem düzeyi: Giriş düzeyi\n\nPython", False) for i in ids})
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
    monkeypatch.setattr(linkedin, "fetch_posting", fake_fetch)
    assert linkedin.fetch_many(["1111111", "2222222"], pause=(0, 0), cooldown=0) == {}
    assert calls == ["1111111", "1111111"]  # one retry after a pause, then stop for this run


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
    monkeypatch.setattr(linkedin, "fetch_many", lambda ids, **kw: {i: linkedin.Posting("Long posting text " * 20, False) for i in ids})
    service = ApplicationService(settings, db, FakeLLM(), FakeTelegram())
    prepared = []
    monkeypatch.setattr(service, "prepare", lambda jid, checked=False: prepared.append(jid))
    service.on_interested(job_id)
    assert prepared == [job_id]
    assert db.get_job(job_id)["description"].startswith("Long posting text")


CLOSED_PAGE = PAGE.replace("<body>", '<body><figure class="closed-job"><figcaption class="closed-job__flavor--closed">Artık başvuru kabul etmiyor</figcaption></figure>')


def test_closed_page_is_detected():
    assert linkedin.is_closed(CLOSED_PAGE)
    assert not linkedin.is_closed(PAGE)


def test_closed_linkedin_job_is_not_scored(db, settings, monkeypatch):
    job_id = add_linkedin_job(db)
    monkeypatch.setattr(linkedin, "fetch_many", lambda ids, **kw: {i: linkedin.Posting("text", True) for i in ids})
    llm = FakeLLM({"score": make_score(90)})
    p = Pipeline(settings, db, llm=llm)
    p.enrich_candidates()
    p.score_candidates()
    job = db.get_job(job_id)
    assert job["closed_at"] and job["status"] == "filtered_out"
    assert llm.calls == []  # no tokens spent on it


def test_thumbs_up_on_closed_job_makes_no_cv(db, settings, monkeypatch):
    from jobhunter.applications import ApplicationService

    job_id = add_linkedin_job(db, status=JobStatus.INTERESTED)
    monkeypatch.setattr(linkedin, "fetch_many", lambda ids, **kw: {i: linkedin.Posting("text", True) for i in ids})
    tg = FakeTelegram()
    llm = FakeLLM()
    ApplicationService(settings, db, llm, tg).on_interested(job_id)
    assert "artık başvuru kabul etmiyor" in tg.texts()
    assert llm.calls == [] and db.get_job(job_id)["status"] == "skipped"
    assert db.jobs_to_tailor() == []  # not retried later either


def test_jobs_gone_from_a_company_board_are_closed(db, settings, monkeypatch):
    from jobhunter.sources import ats

    def board(*jobs):
        return lambda companies: ([Job(source="lever:acme", external_id=t, title=t, company="Acme", url="u") for t in jobs], {})

    monkeypatch.setattr(ats, "fetch_all", board("Backend Engineer", "AI Engineer"))
    p = Pipeline(settings, db, llm=FakeLLM())
    p.collect_ats()
    monkeypatch.setattr(ats, "fetch_all", board("AI Engineer"))
    p.collect_ats()
    closed = {r["title"]: r["closed_at"] for r in db.conn.execute("SELECT title, closed_at FROM jobs")}
    assert closed["Backend Engineer"] and not closed["AI Engineer"]


def test_digest_skips_closed_jobs(db, settings, monkeypatch):
    open_id = add_linkedin_job(db, title="Junior Backend Developer", ext="2000001", status=JobStatus.SCORED)
    closed_id = add_linkedin_job(db, title="Junior AI Engineer", ext="2000002", status=JobStatus.SCORED)
    for jid in (open_id, closed_id):
        db.save_score(jid, make_score(80))
    db.conn.execute("UPDATE jobs SET scored_at = '2026-01-01T00:00:00+00:00'")  # old: checked again
    monkeypatch.setattr(linkedin, "fetch_many", lambda ids, **kw: {
        i: linkedin.Posting("text", i == "2000002") for i in ids})
    tg = FakeTelegram()
    Pipeline(settings, db, llm=FakeLLM(), telegram=tg).digest()
    assert "Junior Backend Developer" in tg.texts() and "Junior AI Engineer" not in tg.texts()
    assert db.get_job(closed_id)["closed_at"]
