"""Job matching: normalization, cross-source dedupe, and the transparent score.

These tests pin the *behaviour the specialist sees*: why a role scored what it
scored, and that the same vacancy from two marketplaces is one match.
"""
from __future__ import annotations

import pytest

from app.connectors.jobs import (
    CITY_COORDS, DedupeConfig, DemoJobSource,
    extract_certifications, extract_preferred_certifications, extract_salary,
    extract_skills, haversine_km, is_duplicate, normalize_demo, to_job,
)
from app.core.models import Client, Job
from app.matching.scorer import JobScorer, MatchConfig


def _client(**over) -> Client:
    base = {
        "full_name": "Test Client", "email": "t@example.test", "location": "Leeds",
        "postcode": "LS6 2AB", "skills": "warehouse operations, picking, packing, "
                                        "stock control, customer service, excel",
        "certifications": "counterbalance forklift, first aid at work",
        "availability": "Immediately",
        "schedule_constraints": "Weekdays only, Early starts (before 8am)",
        "transport": "bus, train", "languages": "English", "salary_expectation": "24000",
        "preferred_job_types": "warehouse / logistics", "max_commute_minutes": "45",
    }
    return Client.from_form({**base, **over}, client_id="cl_t", client_code="JP-T-1")


@pytest.fixture()
def scorer(ctx):
    return JobScorer(MatchConfig.from_config(ctx.cfg.raw))


def _job(**over) -> Job:
    base = dict(
        job_id="job_x", title="Warehouse Operative", normalized_title="warehouse operative",
        employer_name="Bright Logistics", location_city="leeds", lat=53.8008, lon=-1.5491,
        description="Picking and packing, stock control. Full-time.",
        source="adzuna", source_job_id="1", sources=["adzuna"],
        salary_min=24000, salary_max=27000,
        required_skills=["picking", "packing", "stock control"],
        required_certifications=[], schedule="full-time",
    )
    base.update(over)
    return Job(**base)


class TestSalaryExtraction:
    @pytest.mark.parametrize("text,lo,hi", [
        ("£12.50 per hour", 24000, None),          # annualised at 1920h
        ("£38,000 per annum", 38000, None),
        ("£26,000 - £28,000", 26000, 28000),
        ("no salary here", None, None),
    ])
    def test_salary(self, text, lo, hi):
        got_lo, got_hi, _ = extract_salary(text)
        assert got_lo == lo and got_hi == hi


class TestRequirementExtraction:
    def test_negated_requirement_is_not_required(self):
        assert extract_certifications("No forklift needed. Immediate start.") == []

    def test_preferred_is_separated_from_required(self):
        text = "Forklift licence (counterbalance) preferred."
        assert extract_certifications(text) == []
        assert extract_preferred_certifications(text) == ["forklift"]

    def test_essential_is_required(self):
        assert extract_certifications("Forklift licence essential.") == ["forklift"]

    def test_soft_language(self):
        assert extract_certifications("Enhanced DBS required.") == ["dbs"]
        assert extract_certifications("DBS desirable.") == []
        assert extract_preferred_certifications("DBS desirable.") == ["dbs"]

    def test_skills_do_not_pick_up_bare_words(self):
        # "training given" must not register "training" as a required skill
        assert "training" not in extract_skills("Full training given. Packing duties.")


class TestDedupe:
    def test_same_vacancy_two_sources_is_one_job(self):
        a = _job(source="adzuna", title="Warehouse Operative (Nights)",
                 employer_name="Bright Logistics", salary_min=24000, salary_max=27000)
        b = _job(source="jooble", title="Warehouse Operative - Night Shift",
                 employer_name="Bright Logistics", salary_min=None, salary_max=None,
                 lat=None, lon=None)
        assert is_duplicate(a, b, DedupeConfig())

    def test_different_employer_is_not_a_duplicate(self):
        a = _job(employer_name="Bright Logistics")
        b = _job(employer_name="Vale Distribution")
        assert not is_duplicate(a, b, DedupeConfig())

    def test_different_city_is_not_a_duplicate(self):
        a = _job(location_city="leeds", lat=53.8, lon=-1.55)
        b = _job(location_city="manchester", lat=53.48, lon=-2.24)
        assert not is_duplicate(a, b, DedupeConfig())

    def test_dedupe_merges_provenance(self, ctx):
        from app.connectors.jobs import dedupe
        a = to_job(normalize_demo({
            "id": "1", "source": "adzuna", "title": "Warehouse Operative (Nights)",
            "company": {"display_name": "Bright Logistics"},
            "location": {"display_name": "Leeds", "latitude": 53.8, "longitude": -1.55},
            "description": "Picking and packing. 10pm-6am.",
            "salary_min": 24000, "salary_max": 27000, "contract_time": "full_time"}))
        b = to_job(normalize_demo({
            "id": "2", "source": "jooble",
            "title": "Warehouse Operative - Night Shift",
            "company": "Bright Logistics", "location": "Leeds LS10",
            "snippet": "Night warehouse work, picking, packing.",
            "salary": "£12.50 per hour", "type": "Full-time"}))
        unique, report = dedupe([a, b])
        assert len(unique) == 1
        assert report["merged"] == 1
        merged = unique[0]
        assert set(merged.sources) == {"adzuna", "jooble"}
        assert merged.source_ids == {"adzuna": "1", "jooble": "2"}

    def test_real_fixture_dedupes(self):
        source = DemoJobSource()
        raw = source.search({"what": "warehouse logistics", "where": "Leeds"})
        jobs = [to_job(normalize_demo(r)) for r in raw]
        from app.connectors.jobs import dedupe
        unique, report = dedupe(jobs)
        assert report["merged"] >= 1
        warehouse = [j for j in unique
                     if "warehouse operative" in j.normalized_title
                     and j.employer_name == "Bright Logistics"]
        assert len(warehouse) == 1, "the adzuna + jooble night-shift posting is one vacancy"


class TestScoring:
    def test_score_is_bounded_and_has_all_dimensions(self, scorer):
        m = scorer.score(_client(), _job())
        assert 0 <= m.score <= 100
        assert {d.name for d in m.dimensions} == {
            "skills", "location", "schedule", "certifications", "salary", "language"}
        assert m.reasons and m.dimensions

    def test_weights_sum_to_one_and_drive_total(self, scorer):
        m = scorer.score(_client(), _job())
        recomputed = sum(d.score * d.weight for d in m.dimensions)
        assert round(recomputed, 1) == pytest.approx(m.score, abs=0.15)
        assert sum(d.weight for d in m.dimensions) == pytest.approx(1.0)

    def test_missing_skill_is_an_explicit_gap(self, scorer):
        m = scorer.score(_client(skills="packing"),
                         _job(required_skills=["packing", "forklift"]))
        assert any("forklift" in g for g in m.gaps)

    def test_one_certification_away(self, scorer):
        m = scorer.score(_client(certifications="first aid at work"),
                         _job(required_certifications=["dbs"],
                              required_skills=["picking"]))
        assert m.certification_away
        assert m.missing_certifications == ["dbs"]

    def test_two_certs_missing_is_not_one_away(self, scorer):
        m = scorer.score(_client(certifications=""),
                         _job(required_certifications=["dbs", "cscs"],
                              required_skills=["picking"]))
        assert not m.certification_away

    def test_nights_conflicts_with_weekdays_only(self, scorer):
        m = scorer.score(_client(), _job(schedule="nights", description="night shift"))
        sched = next(d for d in m.dimensions if d.name == "schedule")
        assert sched.score < 40
        assert any("conflict" in g for g in m.gaps)

    def test_commute_beyond_limit_is_penalised(self, scorer):
        far = _job(location_city="manchester", lat=53.4808, lon=-2.2426)
        near = _job()
        m_far, m_near = scorer.score(_client(), far), scorer.score(_client(), near)
        loc_far = next(d for d in m_far.dimensions if d.name == "location")
        loc_near = next(d for d in m_near.dimensions if d.name == "location")
        assert loc_far.score < loc_near.score
        assert any("exceeds" in g for g in m_far.gaps)

    def test_salary_below_expectation_penalised(self, scorer):
        low = _job(salary_min=18000, salary_max=19000)
        good = _job(salary_min=24000, salary_max=27000)
        s_low = next(d for d in scorer.score(_client(), low).dimensions
                     if d.name == "salary")
        s_good = next(d for d in scorer.score(_client(), good).dimensions
                      if d.name == "salary")
        assert s_low.score < s_good.score

    def test_missing_language_flagged(self, scorer):
        m = scorer.score(_client(languages="english"),
                         _job(required_languages=["polish"]))
        assert any("polish" in g for g in m.gaps)

    def test_rank_is_sorted_and_thresholded(self, scorer):
        good = _job(job_id="good", required_skills=["picking"])
        bad = _job(job_id="bad", required_skills=["quantum welding", "scuba"],
                   location_city="manchester", lat=53.48, lon=-2.24,
                   schedule="nights", salary_min=9000, salary_max=10000,
                   required_languages=["mandarin"])
        ranked = scorer.rank(_client(), [bad, good])
        assert ranked[0].job_id == "good"
        assert all(m.score >= scorer.cfg.min_score_to_store for m in ranked)

    def test_digest_is_human_readable(self, scorer):
        digest = scorer.digest(scorer.rank(_client(), [_job()]))
        assert "/100" in digest and "+" in digest


class TestDistance:
    def test_haversine_leeds_manchester(self):
        km = haversine_km(CITY_COORDS["leeds"], CITY_COORDS["manchester"])
        assert 55 < km < 80
