"""Unit tests for src/utils.py."""

from datetime import date

from src.utils import (
    classify_role_category,
    extract_tech_keywords,
    merge_intervals_years,
    normalize_profile_url,
    parse_date_range,
)


def test_normalize_profile_url_strips_query_and_trailing_slash() -> None:
    assert (
        normalize_profile_url("https://www.linkedin.com/in/John-Doe/?miniProfileUrn=urn%3Ali%3A123")
        == "https://www.linkedin.com/in/john-doe"
    )
    assert normalize_profile_url("/in/jane-smith/?lipi=abc") == "https://www.linkedin.com/in/jane-smith"
    assert normalize_profile_url("https://linkedin.com/in/alex_k/details/experience/") == "https://www.linkedin.com/in/alex_k"
    assert normalize_profile_url("https://www.linkedin.com/company/openai/") is None


def test_parse_date_range_and_merge_overlapping_intervals() -> None:
    today = date(2026, 12, 12)
    s1, e1, pres1 = parse_date_range("Jan 2022 - Present · 4 yrs 11 mos", today=today)
    assert s1 == date(2022, 1, 1)
    assert e1 == today
    assert pres1 is True

    s2, e2, pres2 = parse_date_range("Mar 2020 - Jun 2022 · 2 yrs 4 mos", today=today)
    assert s2 == date(2020, 3, 1)
    assert e2 == date(2022, 6, 30)
    assert pres2 is False

    # Overlapping [2020-03..2022-06] and [2022-01..2026-12] merge to [2020-03..2026-12] (~6.8 yrs)
    total = merge_intervals_years([(s1, e1), (s2, e2)])
    assert 6.7 <= total <= 6.9


def test_classify_role_category_rules() -> None:
    assert classify_role_category(headline="Aspiring AI Developer", has_experience=False, has_education=True) == "Student"
    assert classify_role_category(headline="Member", has_experience=False, has_education=False) == "Other"
    assert classify_role_category(designation="Senior Technical Recruiter", company="Microsoft", has_experience=True) == "Non-IT Employee"
    assert classify_role_category(designation="Radio Frequency Test Engineer", company="Nokia", has_experience=True) == "Non-IT Employee"
    assert classify_role_category(designation="Software Engineering Manager", company="Contoso", has_experience=True) == "IT Employee"
    assert classify_role_category(designation="Project Lead - Full Stack", company="RM India", has_experience=True) == "IT Employee"
    assert classify_role_category(designation="Programmer Analyst Trainee", company="Cognizant", has_experience=True) == "IT Employee"
    assert classify_role_category(headline="Student at XYZ College", designation="Software Engineer", company="Acme", has_experience=True) == "IT Employee"
    assert classify_role_category(designation="Director", company="Planet Devs", skills="Linux, Security", has_experience=True) == "IT Employee"


def test_extract_tech_keywords_respects_boundaries() -> None:
    hits = extract_tech_keywords(
        "Building AI Agents with Python, LangGraph, Copilot Studio, and React.",
        extra_keywords=["Power Platform"],
    )
    assert "Python" in hits
    assert "LangGraph" in hits
    assert "Copilot Studio" in hits
    assert "React" in hits
    assert "Power Platform" not in hits
