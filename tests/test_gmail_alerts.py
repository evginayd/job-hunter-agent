import base64

from conftest import FakeLLM

from jobhunter.models import ExtractedJob, ExtractedJobs
from jobhunter.sources.gmail_alerts import (
    AlertEmail, canonical_url, extract_jobs, html_with_links, parse_message, source_name,
)

ALERT_HTML = """
<html><head><style>.x{}</style></head><body>
<h2>Your job alert for software engineer</h2>
<a href="https://www.linkedin.com/comm/jobs/view/4123456789/?trackingId=abc&refId=x">Backend Developer</a>
<p>Acme Teknoloji · Istanbul, Türkiye</p>
<a href="https://www.linkedin.com/comm/jobs/view/4999/?trk=1">Junior AI Engineer</a>
<p>Beta · Remote</p>
<a href="https://www.linkedin.com/comm/jobs/view/4123456789/?trackingId=abc&refId=x">View job</a>
<a href="mailto:x@y.com">mail</a>
<a href="https://www.linkedin.com/unsubscribe">Unsubscribe</a>
</body></html>
"""


def test_html_with_links_numbers_each_unique_url_once():
    text, links = html_with_links(ALERT_HTML)
    assert "Backend Developer [L1]" in text and "View job [L1]" in text
    assert "Junior AI Engineer [L2]" in text
    assert len(links) == 3  # mailto skipped, duplicate URL reused
    assert ".x{}" not in text


def test_canonical_url():
    assert canonical_url("https://www.linkedin.com/comm/jobs/view/4123456789/?trackingId=abc") == "https://www.linkedin.com/jobs/view/4123456789/"
    assert canonical_url("https://www.linkedin.com/jobs/view/backend-developer-at-acme-4123456789?x=1") == "https://www.linkedin.com/jobs/view/4123456789/"
    assert canonical_url("https://www.kariyer.net/is-ilani/x-123?utm_source=mail&id=5") == "https://www.kariyer.net/is-ilani/x-123?id=5"


def test_source_name():
    assert source_name("LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>") == "linkedin"
    assert source_name("Kariyer.net <bilgi@mail.kariyer.net>") == "kariyer"


def test_parse_message_finds_nested_html_part():
    data = base64.urlsafe_b64encode(ALERT_HTML.encode()).decode().rstrip("=")
    msg = {"id": "m1", "payload": {"headers": [{"name": "From", "value": "a@linkedin.com"}, {"name": "Subject", "value": "Alert"}],
                                   "parts": [{"mimeType": "multipart/alternative", "parts": [{"mimeType": "text/html", "body": {"data": data}}]}]}}
    email = parse_message(msg)
    assert email.subject == "Alert" and "Backend Developer" in email.html


def _email():
    return AlertEmail(message_id="m1", sender="LinkedIn <jobalerts-noreply@linkedin.com>", subject="Jobs for you", html=ALERT_HTML, text="")


def test_extract_jobs_maps_link_ids_to_real_urls():
    llm = FakeLLM({"extract_alert": ExtractedJobs(is_job_alert=True, jobs=[
        ExtractedJob(title="Backend Developer", company="Acme Teknoloji", location="Istanbul, Türkiye", link_id=1),
        ExtractedJob(title="Junior AI Engineer", company="Beta", location="Remote", link_id=2),
        ExtractedJob(title="No Link Job", company="Gamma", location="", link_id=None),
        ExtractedJob(title="Bad Link Job", company="Delta", location="", link_id=99),
    ])})
    jobs = extract_jobs(llm, "claude-haiku-5-5", _email())
    assert [(j.title, j.url, j.external_id) for j in jobs] == [
        ("Backend Developer", "https://www.linkedin.com/jobs/view/4123456789/", "4123456789"),
        ("Junior AI Engineer", "https://www.linkedin.com/jobs/view/4999/", "4999"),
    ]
    assert all(j.source == "gmail:linkedin" for j in jobs)
    # The model sees link markers, never raw URLs it could garble.
    assert "[L1]" in llm.calls[0]["user"] and "trackingId" not in llm.calls[0]["user"]


def test_extract_jobs_ignores_non_alert_email():
    llm = FakeLLM({"extract_alert": ExtractedJobs(is_job_alert=False, jobs=[
        ExtractedJob(title="X", company="Y", location="", link_id=1)])})
    assert extract_jobs(llm, "m", _email()) == []


def test_expired_permission_is_reported_as_gmail_auth_expired(tmp_path, monkeypatch):
    import json

    import pytest
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials

    from jobhunter.sources.gmail_alerts import GmailAuthExpired, load_credentials

    (tmp_path / "gmail_token.json").write_text(json.dumps({
        "token": "old", "refresh_token": "r", "client_id": "c", "client_secret": "s",
        "token_uri": "https://oauth2.googleapis.com/token", "expiry": "2020-01-01T00:00:00Z",
    }))

    def refuse(self, request):
        raise RefreshError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(Credentials, "refresh", refuse)
    with pytest.raises(GmailAuthExpired):
        load_credentials(tmp_path)
