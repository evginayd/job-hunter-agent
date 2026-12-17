import httpx
import respx

from jobhunter.sources import ats


def test_parse_greenhouse():
    data = {"jobs": [{"id": 7, "title": " Backend Engineer ", "absolute_url": "https://gh/7",
                      "location": {"name": "Istanbul, Turkey"}, "content": "&lt;p&gt;Python &amp;amp; Go&lt;/p&gt;",
                      "updated_at": "2026-12-01T00:00:00Z", "company_name": "Rollic Games"}]}
    [job] = ats.parse_greenhouse(data, "rollic", "Rollic")
    assert (job.title, job.company, job.location, job.description) == ("Backend Engineer", "Rollic Games", "Istanbul, Turkey", "Python & Go")
    assert job.source == "greenhouse:rollic" and job.external_id == "7"


def test_parse_lever_joins_lists_and_marks_remote():
    data = [{"id": "abc", "text": "Software Engineer", "hostedUrl": "https://lever/abc",
             "categories": {"location": "Istanbul"}, "workplaceType": "remote",
             "descriptionPlain": "Intro", "lists": [{"text": "Requirements", "content": "<li>Python</li>"}],
             "additionalPlain": "Benefits", "createdAt": 1765000000000}]
    [job] = ats.parse_lever(data, "x", "X")
    assert job.location == "Istanbul (Remote)"
    assert job.description == "Intro\nRequirements\nPython\nBenefits"
    assert job.posted_at.startswith("2025-12")


def test_parse_ashby_skips_unlisted():
    data = {"jobs": [
        {"id": "1", "title": "AI Engineer", "location": "Istanbul", "secondaryLocations": [{"location": "Ankara"}],
         "jobUrl": "https://ashby/1", "descriptionPlain": "LLMs", "isRemote": False},
        {"id": "2", "title": "Hidden", "isListed": False, "location": "Istanbul", "jobUrl": "u"},
    ]}
    jobs = ats.parse_ashby(data, "codeway", "Codeway")
    assert [j.title for j in jobs] == ["AI Engineer"]
    assert jobs[0].location == "Istanbul, Ankara"


def test_parse_workable():
    data = {"name": "Acme", "jobs": [{"title": "Developer", "shortcode": "AB1", "url": "https://w/AB1",
                                      "city": "Istanbul", "country": "Turkey", "telecommuting": True,
                                      "description": "<p>React</p>"}]}
    [job] = ats.parse_workable(data, "acme", "fallback")
    assert (job.company, job.location, job.description) == ("Acme", "Istanbul, Turkey (Remote)", "React")


def test_parse_smartrecruiters_defers_description():
    data = {"content": [{"id": "99", "name": "Data Engineer", "location": {"city": "İstanbul", "country": "tr"},
                         "company": {"name": "Delivery Hero"}, "ref": "https://api/99"}]}
    [job] = ats.parse_smartrecruiters(data, "deliveryhero", "DH")
    assert job.description == "" and job.detail_url == "https://api/99"
    assert job.url == "https://jobs.smartrecruiters.com/deliveryhero/99"
    detail = {"jobAd": {"sections": {"jobDescription": {"title": "The role", "text": "<p>Build pipelines</p>"}}}}
    assert ats.parse_smartrecruiters_detail(detail) == "The role\nBuild pipelines"


@respx.mock
def test_fetch_company_applies_query_and_location_hint():
    route = respx.get("https://api.lever.co/v0/postings/peakgames?mode=json&x=1").mock(
        return_value=httpx.Response(200, json=[{"id": "1", "text": "Software Engineer", "hostedUrl": "u",
                                                "categories": {"location": "Full-time"}}])
    )
    with httpx.Client() as client:
        [job] = ats.fetch_company(client, "lever", "peakgames", "Peak", query="x=1", location_hint="Istanbul")
    assert route.called
    assert job.location == "Istanbul (Full-time)"


@respx.mock
def test_fetch_all_survives_a_broken_board():
    respx.get(ats.lever_url("good")).mock(return_value=httpx.Response(200, json=[]))
    respx.get(ats.lever_url("bad")).mock(return_value=httpx.Response(404))
    jobs, errors = ats.fetch_all([{"name": "Good", "ats": "lever", "slug": "good"},
                                  {"name": "Bad", "ats": "lever", "slug": "bad"}])
    assert jobs == [] and list(errors) == ["Bad"]
