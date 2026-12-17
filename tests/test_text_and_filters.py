import pytest

from jobhunter.filters import prefilter
from jobhunter.models import Job
from jobhunter.text import contains_term, html_to_text, normalize


def test_normalize_folds_turkish_characters():
    assert normalize("Kıdemli Yazılım Geliştirici, İSTANBUL") == "kidemli yazilim gelistirici istanbul"
    assert normalize("Şişli / Üsküdar - Çağrı") == "sisli uskudar cagri"


def test_contains_term_matches_whole_words_only():
    text = normalize("Email Marketing Specialist")
    assert not contains_term(text, "ai")
    assert contains_term(normalize("AI Engineer"), "ai")
    assert contains_term(normalize("Full-Stack Developer"), "full stack")


def test_html_to_text_handles_escaped_html():
    assert html_to_text("&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Python&lt;/li&gt;&lt;/ul&gt;") == "Hello & welcome\nPython"


@pytest.fixture
def cfg(settings):
    return settings.section("prefilter")


@pytest.mark.parametrize(
    "title, location, keep",
    [
        ("Software Engineer (New Grad)", "Istanbul", True),
        ("Yazılım Geliştirici", "İstanbul, Türkiye", True),
        ("Backend Developer", "", True),  # unknown location is kept
        ("AI Engineer", "Turkey (Remote)", True),
        ("Senior Backend Engineer", "Istanbul", False),
        ("Kıdemli Yazılım Mühendisi", "İstanbul", False),
        ("Sr. Frontend Developer", "Istanbul", False),
        ("Software Engineering Intern", "Istanbul", False),
        ("Accounting Specialist", "Istanbul", False),
        ("Software Engineer", "Bogota, Colombia", False),
        ("Backend Developer", "Sancaktepe (Ofiste)", True),  # Istanbul district only
        ("Backend Developer", "Kadıköy, İstanbul", True),
        ("Backend Developer", "Çankaya (Ofiste)", False),  # Ankara district
    ],
)
def test_prefilter(cfg, title, location, keep):
    assert prefilter(title, location, cfg)[0] is keep


def test_fingerprint_ignores_case_turkish_chars_and_legal_suffix():
    a = Job(source="a", external_id="1", title="Yazılım Geliştirici", company="Insider A.Ş.", url="u")
    b = Job(source="b", external_id="2", title="YAZILIM GELİŞTİRİCİ", company="insider", url="v")
    c = Job(source="b", external_id="3", title="Backend Developer", company="Insider", url="w")
    assert a.fingerprint == b.fingerprint
    assert a.fingerprint != c.fingerprint
