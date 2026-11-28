"""Regression tests for the three smoke-test failures.

Each test here failed (or would have passed for the wrong reason) before the fix:

1. `Flow E` never checked for a human approval, so an interview could be booked
   for a match the specialist had not approved — and a client without consent
   could be put in front of an employer.
2. `Flow C` matched clients who had not consented, and `job_id` was derived from
   the literal title, so a provider re-wording a vacancy produced a second match
   for the same client+job pair (the "8 -> 14" count).
3. The smoke harness skipped Flow E/F assertions instead of failing them.
"""
from __future__ import annotations

import json

import pytest

from app.connectors import jobs as J
from app.connectors.jobs import (
    job_fingerprint, job_identity, title_identity, titles_merge, to_job, normalize_demo,
)
from app.core.models import FollowUp, Match
from tests.helpers import load_fixture


# --------------------------------------------------------------------------- #
# 1. Vacancy identity: a re-worded title is the same vacancy
# --------------------------------------------------------------------------- #
class TestJobIdentity:
    @pytest.mark.parametrize("a,b", [
        ("Warehouse Operative (Nights)", "Nights Warehouse Operative"),
        ("Warehouse Operative", "Warehouse Operative - Immediate Start"),
        ("Care Assistant", "Senior Care Assistant"),
        ("  warehouse   OPERATIVE ", "Warehouse Operative"),
    ])
    def test_reworded_titles_share_an_identity(self, a, b):
        assert title_identity(a) == title_identity(b)
        assert job_fingerprint("Bright Logistics", a, "leeds") == \
            job_fingerprint("Bright Logistics", b, "leeds")

    @pytest.mark.parametrize("a,b", [
        ("Cleaner", "Night Cleaner"),              # different shift pattern
        ("Reach Truck Driver", "Forklift Driver"),  # different job family
        ("Packing Operative", "Warehouse Operative"),
    ])
    def test_genuinely_different_roles_stay_distinct(self, a, b):
        assert title_identity(a) != title_identity(b)
        assert not titles_merge(a, b)

    def test_merge_tolerates_a_shift_word_only_in_a_decoration(self):
        # "Cleaner (Nights)" is a decorated "Cleaner", so it merges...
        assert titles_merge("Cleaner", "Cleaner (Nights)")
        # ...but a bare "Night Cleaner" is a different shift pattern.
        assert not titles_merge("Cleaner", "Night Cleaner")

    def test_identity_ignores_the_fields_a_provider_edits(self):
        base = {"title": "Warehouse Operative", "description": "Pick and pack.",
                "salary_min": 24000, "salary_max": 26000, "redirect_url": "https://x/1"}
        edited = {**base, "description": "Picking and packing in a busy depot. Apply now!",
                  "salary_min": 25000, "salary_max": 27000, "redirect_url": "https://x/2"}
        job = {"id": "1", "company": {"display_name": "Bright Logistics"},
               "location": {"display_name": "Leeds", "area": ["West Yorkshire"]},
               "created": "2026-11-01T00:00:00Z", **base}
        job2 = {**job, **edited, "created": "2026-11-20T00:00:00Z"}
        a, b = to_job(normalize_demo(job)), to_job(normalize_demo(job2))
        assert a.job_id == b.job_id
        assert a.dedupe_fingerprint == b.dedupe_fingerprint


class TestJobUpsertIsStableAcrossDays:
    def _client(self, ctx):
        from app.core.models import Client
        answers = ctx.forms.normalize_submission(load_fixture("form_submission"))
        c = Client.from_form(answers, client_id="cl_test", client_code="JP-TS-0001")
        c.dedupe_key = f"email:{c.email_normalized}"
        return ctx.crm.upsert_client(c)

    def test_reworded_vacancy_updates_the_existing_job_row(self, ctx):
        raw = {"id": "v1", "title": "Warehouse Operative (Nights)",
               "company": {"display_name": "Bright Logistics"},
               "location": {"display_name": "Leeds", "area": ["West Yorkshire"]},
               "description": "Night shift picking.", "created": "2026-11-01"}
        first = to_job(normalize_demo(raw))
        saved = ctx.crm.upsert_job(first)
        # next day the provider renames the same vacancy
        renamed = to_job(normalize_demo({**raw, "title": "Nights Warehouse Operative",
                                         "description": "Now with a joining bonus."}))
        merged = ctx.crm.upsert_job(renamed)
        assert len(ctx.crm.list_jobs()) == 1, "a reworded vacancy must not add a job row"
        assert merged.job_id == saved.job_id, "first sighting keeps the job id"
        assert merged.title == "Nights Warehouse Operative", "the display title refreshes"
        assert "joining bonus" in merged.description

    def test_reworded_vacancy_does_not_add_a_second_match(self, ctx, monkeypatch):
        """The exact daily-sweep regression: 1 match must stay 1.

        The demo feed is narrowed to the single vacancy under test, otherwise the
        top-N window hides the duplicate behind other roles.
        """
        from app.flows.orchestrator import Orchestrator
        client = self._client(ctx)
        orch = Orchestrator(ctx)
        _narrow_demo_feed(ctx)
        raw = {"id": "v1", "title": "Warehouse Operative (Nights)",
               "company": {"display_name": "Bright Logistics"},
               "location": {"display_name": "Leeds", "area": ["West Yorkshire"]},
               "description": "Night shift picking and packing.", "created": "2026-11-01"}
        ctx.crm.upsert_job(to_job(normalize_demo(raw)))
        # score it once, as Flow C would
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "d1"})
        before = len(ctx.crm.list_matches(client.client_id))
        assert before >= 1
        jobs_before = {m.job_id for m in ctx.crm.list_matches(client.client_id)}

        # day 2: same vacancy, provider-side reword -> must not create a new pair
        renamed = to_job(normalize_demo({**raw, "title": "Nights Warehouse Operative"}))
        ctx.crm.upsert_job(renamed)
        orch.matching.run({"client_id": client.client_id, "reason": "scheduled",
                           "as_of": "2026-12-06"})
        after = len(ctx.crm.list_matches(client.client_id))
        assert len(ctx.crm.list_jobs()) == 1
        assert after == before, f"duplicate match row created: {before} -> {after}"
        assert {m.job_id for m in ctx.crm.list_matches(client.client_id)} == jobs_before


# --------------------------------------------------------------------------- #
# 2. Matching must respect consent and must not inflate the match table
# --------------------------------------------------------------------------- #
def _make_client(ctx, *, consent: bool, cid: str, email: str, code: str):
    from app.core.models import Client
    answers = ctx.forms.normalize_submission(load_fixture("form_submission"))
    answers["consent_share_cv"] = consent
    c = Client.from_form(answers, client_id=cid, client_code=code)
    c.dedupe_key = f"email:{email}"
    c.email = email
    return ctx.crm.upsert_client(c)


class TestMatchingConsentGate:
    def test_non_consenting_client_is_skipped_and_told_why(self, orch, ctx):
        client = _make_client(ctx, consent=False, cid="cl_nc", email="nc@example.test",
                              code="JP-NC-0001")
        result = orch.matching.run({"client_id": client.client_id, "reason": "test",
                                    "run_key": "a"}).as_dict()
        assert result["status"] == "ok"
        assert result["counters"]["clients"] == 0
        assert [s["client_id"] for s in result["counters"]["skipped_no_consent"]] == ["cl_nc"]
        assert ctx.crm.list_matches(client.client_id) == []
        # the specialist gets a task rather than silence
        assert any(t["kind"] == "consent_missing" for t in ctx.state.open_tasks())
        # and the decision is auditable
        assert any(e["action"] == "matching.skipped_no_consent" for e in ctx.audit.entries())

    def test_consenting_client_is_matched(self, orch, ctx):
        client = _make_client(ctx, consent=True, cid="cl_yes", email="yes@example.test",
                              code="JP-YE-0001")
        result = orch.matching.run({"client_id": client.client_id, "reason": "test",
                                    "run_key": "a"}).as_dict()
        assert result["counters"]["clients"] == 1
        assert result["counters"]["skipped_no_consent"] == []
        assert ctx.crm.list_matches(client.client_id)

    def test_gate_can_be_disabled_by_config(self, orch, ctx, monkeypatch):
        monkeypatch.setitem(ctx.cfg.raw["privacy"], "require_consent_before_sharing", False)
        client = _make_client(ctx, consent=False, cid="cl_nc2", email="nc2@example.test",
                              code="JP-NC-0002")
        result = orch.matching.run({"client_id": client.client_id, "reason": "test",
                                    "run_key": "a"}).as_dict()
        assert result["counters"]["clients"] == 1


def _narrow_demo_feed(ctx, keep_titles: tuple[str, ...] = ()) -> None:
    """Restrict job sources to a known set of vacancies (or a single fixture row)."""
    for source in ctx.job_sources:
        if not hasattr(source, "data"):
            continue
        jobs = source.data.get("jobs")
        if jobs is None:
            continue
        if keep_titles:
            source.data["jobs"] = [j for j in jobs if j.get("title") in keep_titles]
        else:
            source.data["jobs"] = jobs[:1]


class TestDailySweepDoesNotInflateMatches:
    def test_second_client_added_before_a_sweep_does_not_duplicate_the_first(self, orch, ctx):
        """The 8 -> 14 regression, reproduced end to end."""
        consented = _make_client(ctx, consent=True, cid="cl_a", email="a@example.test",
                                 code="JP-A-0001")
        orch.matching.run({"client_id": consented.client_id, "reason": "test", "run_key": "1"})
        assert len(ctx.crm.list_matches(consented.client_id)) >= 5
        # second client WITHOUT consent, holding one historical match — exactly the
        # shape the smoke test creates. Matching them would add ~6 rows, which is
        # what turned 8 matches into 14 on the next sweep.
        manual = _make_client(ctx, consent=False, cid="cl_b", email="b@example.test",
                              code="JP-B-0001")
        target = ctx.crm.list_matches(consented.client_id)[0]
        # the smoke's consent fixture: one hand-made match on the second client
        ctx.crm.save_match(Match(
            match_id="m_fixture", client_id=manual.client_id, client_code=manual.client_code,
            client_name=manual.full_name, job_id=target.job_id, job_title=target.job_title,
            employer_name=target.employer_name, score=90.0, band="excellent",
            status="approved", reasons=["fixture"], gaps=[], scored_at="2026-11-28T00:00:00Z"))
        before = len(ctx.crm.list_matches())

        daily = orch.daily_run(as_of="2026-12-05")

        after = len(ctx.crm.list_matches())
        assert after == before, f"daily sweep inflated matches: {before} -> {after}"
        # the consented client is swept; the non-consenting one is skipped, so the
        # historical match on cl_b is neither re-scored nor duplicated
        assert [s["client_id"] for s in daily["matching"]["counters"]["skipped_no_consent"]] \
            == [manual.client_id]
        assert [p["client_id"] for p in daily["matching"]["counters"]["per_client"]] \
            == [consented.client_id]
        # the second sweep on a new day must not re-score or duplicate anything either
        orch.daily_run(as_of="2026-12-06")
        assert len(ctx.crm.list_matches()) == after

    def test_duplicate_rows_from_an_older_build_are_collapsed(self, orch, ctx):
        """Same vacancy under two job ids (pre-fix data): collapse, keep decisions."""
        client = _make_client(ctx, consent=True, cid="cl_dup", email="dup@example.test",
                              code="JP-DU-0001")
        _narrow_demo_feed(ctx)      # isolate the vacancy under test
        raw = {"id": "v1", "title": "Warehouse Operative (Nights)",
               "company": {"display_name": "Bright Logistics"},
               "location": {"display_name": "Leeds", "area": ["West Yorkshire"]},
               "description": "Night shift.", "created": "2026-11-01"}
        job = to_job(normalize_demo(raw))
        ctx.crm.upsert_job(job)
        # simulate the old bug: a second job row with a different fingerprint
        legacy = to_job(normalize_demo({**raw, "title": "Nights Warehouse Operative"}))
        legacy.job_id = "job_legacy0001"
        legacy.dedupe_fingerprint = "legacyfingerprint"
        legacy.job_identity = "legacy identity"
        ctx.crm.upsert_job(legacy)

        approved = ctx.crm.save_match(Match(
            match_id="m_old_approved", client_id=client.client_id,
            client_code=client.client_code, client_name=client.full_name,
            job_id=job.job_id, job_title=job.title, employer_name=job.employer_name,
            score=88.0, band="excellent", status="approved", reasons=["r"], gaps=[],
            scored_at="2026-11-01T00:00:00Z"))
        ctx.state.record_decision(approved.match_id, "approved", "specialist")
        dupe = ctx.crm.save_match(Match(
            match_id="m_old_dupe", client_id=client.client_id,
            client_code=client.client_code, client_name=client.full_name,
            job_id=legacy.job_id, job_title=legacy.title, employer_name=legacy.employer_name,
            score=41.0, band="stretch", status="recommended", reasons=["r"], gaps=[],
            scored_at="2026-11-02T00:00:00Z"))
        assert len(ctx.crm.list_matches(client.client_id)) == 2

        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "x"})
        remaining = ctx.crm.list_matches(client.client_id)
        assert all(m.match_id != dupe.match_id for m in remaining), "duplicate not collapsed"
        assert any(m.match_id == approved.match_id for m in remaining), \
            "a row carrying a human decision must never be deleted"


# --------------------------------------------------------------------------- #
# 3. Flow E: approval gate, consent, past slots, no tz database
# --------------------------------------------------------------------------- #
def _match_and_approve(orch, ctx, client):
    orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "m"})
    match = ctx.crm.list_matches(client.client_id)[0]
    orch.approve_match(match.match_id)
    return match


class TestInterviewApprovalGate:
    def test_interview_refused_without_a_recorded_approval(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "m"})
        match = ctx.crm.list_matches(client.client_id)[0]
        result = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        assert result["status"] == "blocked"
        assert result["counters"]["blocked"] == "match_not_approved"
        assert ctx.crm.list_interviews(client.client_id) == []
        assert any(t["kind"] == "interview_unapproved" for t in ctx.state.open_tasks())
        assert any(e["action"] == "flow.blocked" for e in ctx.audit.entries())

    def test_interview_refused_for_a_declined_match(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "m"})
        match = ctx.crm.list_matches(client.client_id)[0]
        orch.decline_match(match.match_id, note="not a fit")
        result = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        assert result["status"] == "blocked"
        assert ctx.crm.list_interviews(client.client_id) == []

    def test_interview_refused_when_consent_was_withdrawn(self, orch, ctx, client):
        match = _match_and_approve(orch, ctx, client)
        ctx.crm.update_client(client.client_id, {"consent_share_cv": False, "consent_at": ""})
        result = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        assert result["status"] == "failed"
        assert "consented" in result["error"].lower()
        assert ctx.crm.list_interviews(client.client_id) == []

    def test_past_slot_is_rejected(self, orch, ctx, client):
        match = _match_and_approve(orch, ctx, client)
        result = orch.request_interview(match.match_id, starts_at="2020-01-06 09:00")
        assert result["status"] == "failed"
        assert "past" in result["error"].lower()
        assert ctx.crm.list_interviews(client.client_id) == []

    def test_approved_match_still_schedules_normally(self, orch, ctx, client):
        match = _match_and_approve(orch, ctx, client)
        result = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        assert result["status"] == "ok"
        assert result["counters"]["meet_link"].startswith("https://meet.google.com/")
        assert result["counters"]["reminders_scheduled"] == [24, 2]


class TestInterviewWorksWithoutGoogleOrTzData:
    """Demo mode must schedule interviews with zero credentials and no tzdata."""

    def test_schedules_with_utc_fallback_when_the_tz_database_is_missing(
            self, orch, ctx, client, monkeypatch):
        import app.flows.e_interview as eiv

        def no_tz(key, *a, **k):  # noqa: ANN001
            raise Exception(f"No time zone found with key {key}")

        monkeypatch.setattr(eiv, "ZoneInfo", no_tz)
        monkeypatch.setattr(eiv, "_has_utc", lambda: False)

        match = _match_and_approve(orch, ctx, client)
        result = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        counters = result["counters"]
        assert result["status"] == "ok"
        assert counters["timezone"]["source"] == "utc-fallback"
        assert counters["meet_link"].startswith("https://meet.google.com/")
        assert len(counters["confirmations"]) >= 2
        assert counters["reminders_scheduled"] == [24, 2]
        interview = ctx.crm.list_interviews(client.client_id)[0]
        assert interview.meet_link == counters["meet_link"]
        assert interview.calendar_event_id

    def test_live_mode_still_requires_a_real_timezone(self, orch, ctx, client, monkeypatch):
        import app.flows.e_interview as eiv

        def no_tz(key, *a, **k):  # noqa: ANN001
            raise Exception(f"No time zone found with key {key}")

        monkeypatch.setattr(eiv, "ZoneInfo", no_tz)
        monkeypatch.setattr(type(ctx), "mode", property(lambda self: "live"))
        match = _match_and_approve(orch, ctx, client)
        result = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        assert result["status"] == "failed"
        assert "time zone" in result["error"].lower()


class TestInterviewDoesNotClaimAFalseShare:
    def test_match_is_not_marked_shared_without_outreach(self, orch, ctx, client):
        match = _match_and_approve(orch, ctx, client)
        # approval alone does not create outreach in this test (no CV/submission step)
        ctx.crm.update_client(client.client_id, {"pipeline_stage": "shortlisted"})
        result = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        assert result["status"] == "ok"
        statuses = {o.status for o in ctx.crm.list_outreach(match.match_id)}
        if not statuses & {"sent", "drafted"}:
            assert ctx.crm.get_match(match.match_id).status != "shared"
            assert any(t["kind"] == "cv_not_submitted" for t in ctx.state.open_tasks())

    def test_employer_autosend_stays_off_by_default(self, ctx):
        assert ctx.cfg.get("flows.flags.employer_email_autosend") is False
        assert ctx.cfg.get("flows.flags.auto_advance_pipeline") is False
