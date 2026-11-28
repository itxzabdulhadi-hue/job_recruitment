"""Flow-level behaviour: intake, CV, matching, outreach, interview, follow-up."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.models import Client
from app.core.state import StateStore
from tests.helpers import load_fixture


def _submit(orch, fixture: str = "form_submission", **over):
    payload = load_fixture(fixture)
    payload.update(over)
    return orch.on_form_submission(payload)


class TestFlowAIntake:
    def test_end_to_end_success_criteria(self, orch, ctx):
        """Spec §10: one submission -> CRM, Sheets, CV, matches, alert. Zero duplicates."""
        result = _submit(orch)
        assert result["status"] == "ok"
        c = result["counters"]

        clients = ctx.crm.list_clients()
        assert len(clients) == 1
        client = clients[0]
        assert client.consent_share_cv is True
        assert client.consent_text_version
        assert client.skills and client.work_history

        assert c["sheets"]["Clients"] == 1
        assert c["B_cv_status"] == "ok"
        assert c["C_matching_status"] == "ok"
        assert c["welcome_email"] == "sent"
        assert c["task_id"]

        assert ctx.crm.list_documents(client.client_id)
        assert ctx.crm.list_matches(client.client_id)
        mails = (ctx.runtime_dir / "mail" / "index.jsonl").read_text().splitlines()
        subjects = [json.loads(m)["subject"] for m in mails]
        assert any("Welcome" in s for s in subjects)
        assert any("CV draft" in s for s in subjects)
        assert any("new matches" in s for s in subjects)

    def test_duplicate_submission_is_a_noop(self, orch, ctx):
        _submit(orch)
        before = (len(ctx.crm.list_clients()), len(ctx.crm.list_matches()),
                  len(ctx.crm.list_documents(ctx.crm.list_clients()[0].client_id)))
        again = _submit(orch)
        after = (len(ctx.crm.list_clients()), len(ctx.crm.list_matches()),
                 len(ctx.crm.list_documents(ctx.crm.list_clients()[0].client_id)))
        assert again["status"] == "duplicate"
        assert before == after

    def test_new_response_id_same_person_merges(self, orch, ctx):
        payload = load_fixture("form_submission")
        orch.on_form_submission(payload)
        variant = json.loads(json.dumps(payload))
        variant["responseId"] = "resp-second"
        variant["answers"]["q_skills"]["textAnswers"]["answers"][0]["value"] += ", forklift"
        orch.on_form_submission(variant)
        clients = ctx.crm.list_clients()
        assert len(clients) == 1
        assert "forklift" in clients[0].skills

    def test_invalid_submission_is_parked_not_crashed(self, orch, ctx):
        bad = {"responseId": "resp-bad", "answers": {
            "q_full_name": {"textAnswers": {"answers": [{"value": "No Contact"}]}},
            "q_email": {"textAnswers": {"answers": [{"value": "not-an-email"}]}},
        }}
        result = orch.on_form_submission(bad)
        assert result["status"] == "ok"
        assert result["counters"]["rejected"] is True
        assert ctx.crm.list_clients() == []
        assert any(t["kind"] == "intake_rejected" for t in ctx.state.open_tasks())
        # the rejected payload is preserved for the specialist
        assert result["counters"]["task_id"]

    def test_missing_consent_opens_consent_task(self, orch, ctx):
        payload = load_fixture("form_submission")
        payload["responseId"] = "resp-noconsent"
        payload["answers"]["q_consent_share_cv"] = {
            "textAnswers": {"answers": [{"value": "No, not yet"}]}}
        result = orch.on_form_submission(payload)
        assert result["counters"]["consent_missing"] is True
        assert any(t["kind"] == "consent_missing" for t in ctx.state.open_tasks())
        assert ctx.crm.list_clients()[0].consent_share_cv is False
        # the CV is still generated for the client, it just cannot be shared
        assert result["counters"]["B_cv_status"] == "ok"

    def test_downstream_failure_does_not_erase_the_client(self, orch, ctx, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("matching API is down")

        monkeypatch.setattr(orch.matching, "run", boom)
        result = orch.on_form_submission(load_fixture("form_submission"))
        assert result["status"] == "ok"
        assert len(ctx.crm.list_clients()) == 1
        assert result["counters"].get("downstream_failures")
        assert result["counters"]["downstream_failures"][0]["flow"] == "C_matching"


class TestFlowBCV:
    def test_cv_is_generated_attached_and_emailed(self, orch, ctx, client):
        result = orch.cv.run({"client_id": client.client_id, "reason": "test"}).as_dict()
        assert result["status"] == "ok"
        updated = ctx.crm.get_client(client.client_id)
        assert updated.cv_document_id.startswith("cv_")
        assert updated.pipeline_stage == "cv_ready"
        docs = ctx.crm.list_documents(client.client_id)
        p = Path(docs[0]["path"])
        assert p.exists() and p.suffix == ".pdf" and p.stat().st_size > 1500

    def test_cv_is_idempotent_for_unchanged_client(self, orch, ctx, client):
        orch.cv.run({"client_id": client.client_id, "reason": "test"})
        again = orch.cv.run({"client_id": client.client_id, "reason": "test"}).as_dict()
        # identical input => idempotency key already completed => skipped as a duplicate
        assert again["status"] == "duplicate"
        assert ctx.crm.get_client(client.client_id).cv_version == 1

    def test_cv_regenerates_when_profile_changes(self, orch, ctx, client):
        orch.cv.run({"client_id": client.client_id, "reason": "test"})
        ctx.crm.update_client(client.client_id, {"skills": client.skills + ["forklift"]})
        second = orch.cv.run({"client_id": client.client_id, "reason": "updated"}).as_dict()
        assert second["counters"].get("skipped") is not True
        assert ctx.crm.get_client(client.client_id).cv_version == 2

    def test_barriers_never_appear_in_the_cv(self, orch, ctx, client):
        html_path = None
        orch.cv.run({"client_id": client.client_id, "reason": "test"})
        for doc in ctx.crm.list_documents(client.client_id):
            p = Path(doc["path"])
            html_path = p.with_suffix(".html")
        body = html_path.read_text()
        assert "caring responsibilities" not in body.lower()
        assert "step-free" not in body.lower()


class TestFlowCMatching:
    def test_matches_stored_with_reasons_and_scores(self, orch, ctx, client):
        result = orch.matching.run({"client_id": client.client_id,
                                    "reason": "test", "run_key": "k1"}).as_dict()
        assert result["status"] == "ok"
        matches = ctx.crm.list_matches(client.client_id)
        assert matches
        for m in matches:
            assert 0 <= m.score <= 100
            assert m.reasons
            assert m.band in {"excellent", "strong", "possible", "stretch"}

    def test_rescoring_updates_rather_than_duplicates(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "a"})
        first = len(ctx.crm.list_matches(client.client_id))
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "b"})
        assert len(ctx.crm.list_matches(client.client_id)) == first

    def test_decisions_are_preserved_across_rescoring(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "a"})
        target = ctx.crm.list_matches(client.client_id)[0]
        orch.decline_match(target.match_id, note="not suitable")
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "b"})
        assert ctx.crm.get_match(target.match_id).status == "declined"

    def test_job_source_failure_is_isolated(self, orch, ctx, client):
        class Broken:
            name = "broken"

            def search(self, query):
                raise RuntimeError("marketplace 503")

        orch.matching.ctx.job_sources = [Broken()]   # type: ignore[assignment]
        result = orch.matching.run({"client_id": client.client_id,
                                    "reason": "test", "run_key": "isolated"}).as_dict()
        assert result["status"] == "ok"
        logs = [e for e in ctx.audit.entries() if e["action"] == "matching.source_error"]
        assert logs


class TestFlowDOutreach:
    def _approved_match(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "m"})
        match = ctx.crm.list_matches(client.client_id)[0]
        ctx.state.record_decision(match.match_id, "approved", "tester", "")
        match.status = "approved"
        ctx.crm.save_match(match)
        return match

    def test_requires_approval(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "m"})
        match = ctx.crm.list_matches(client.client_id)[0]
        result = orch.outreach.run({"match_id": match.match_id}).as_dict()
        assert result["status"] == "blocked"
        assert result["counters"]["blocked"] == "match_not_approved"

    def test_approved_outreach_drafts_employer_and_emails_client(self, orch, ctx, client):
        match = self._approved_match(orch, ctx, client)
        result = orch.approve_match(match.match_id, note="go")
        counters = result["outreach"]["counters"]
        assert counters["employer_outreach"] == "drafted"     # human-in-the-loop
        assert counters["client_outreach"] == "sent"
        assert counters["followup_due"]
        outreach = ctx.crm.list_outreach(match.match_id)
        assert {o.recipient_kind for o in outreach} == {"employer", "client"}
        assert ctx.crm.get_match(match.match_id).status == "shared"

    def test_employer_email_has_cv_attached(self, orch, ctx, client):
        match = self._approved_match(orch, ctx, client)
        orch.approve_match(match.match_id, note="go")
        drafts = list((ctx.runtime_dir / "mail" / "drafts").glob("*.eml"))
        assert drafts
        from email import message_from_bytes, policy
        msg = message_from_bytes(drafts[0].read_bytes(), policy=policy.default)
        names = [p.get_filename() for p in msg.walk() if p.get_filename()]
        assert names and names[0].endswith(".pdf")

    def test_consent_gate_blocks_outreach(self, orch, ctx, client):
        match = self._approved_match(orch, ctx, client)
        ctx.crm.update_client(client.client_id, {"consent_share_cv": False})
        result = orch.outreach.run({"match_id": match.match_id, "force": True}).as_dict()
        assert result["status"] == "failed"
        assert "consented" in result["error"].lower()
        assert any(t["kind"] == "consent_blocked" for t in ctx.state.open_tasks())

    def test_missing_employer_contact_opens_task(self, orch, ctx, client, monkeypatch):
        monkeypatch.setattr(orch.outreach, "_employer_email", lambda job, match: "")
        match = self._approved_match(orch, ctx, client)
        result = orch.approve_match(match.match_id)
        counters = result["outreach"]["counters"]
        assert counters["employer_outreach"] == "skipped_no_contact"
        assert any(t["kind"] == "missing_employer_contact" for t in ctx.state.open_tasks())

    def test_reapproval_is_idempotent(self, orch, ctx, client):
        match = self._approved_match(orch, ctx, client)
        orch.approve_match(match.match_id)
        n_outreach = len(ctx.crm.list_outreach())
        orch.approve_match(match.match_id)
        assert len(ctx.crm.list_outreach()) == n_outreach


class TestFlowEInterview:
    def test_schedules_meet_and_emails_confirmations(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "m"})
        match = ctx.crm.list_matches(client.client_id)[0]
        orch.approve_match(match.match_id)
        result = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        c = result["counters"]
        assert result["status"] == "ok"
        assert c["meet_link"].startswith("https://meet.google.com/")
        assert len(c["confirmations"]) >= 2
        assert c["reminders_scheduled"]
        interview = ctx.crm.list_interviews(client.client_id)[0]
        assert interview.calendar_event_id
        assert ctx.crm.get_client(client.client_id).pipeline_stage == "interview_scheduled"

    def test_reschedule_same_slot_is_idempotent(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "m"})
        match = ctx.crm.list_matches(client.client_id)[0]
        orch.approve_match(match.match_id)
        first = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        second = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        interviews = ctx.crm.list_interviews(client.client_id)
        assert second["status"] == "duplicate"
        assert len(interviews) == 1
        assert interviews[0].meet_link == first["counters"]["meet_link"]

    def test_bad_slot_is_rejected_cleanly(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "m"})
        match = ctx.crm.list_matches(client.client_id)[0]
        orch.approve_match(match.match_id)      # approval is a precondition for E
        result = orch.request_interview(match.match_id, starts_at="next tuesday-ish")
        assert result["status"] == "failed"
        assert "unparseable" in result["error"]


class TestFlowFFollowUp:
    def test_interview_outcome_schedules_chain_and_proposes_stage(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "test", "run_key": "m"})
        match = ctx.crm.list_matches(client.client_id)[0]
        orch.approve_match(match.match_id)
        iv = orch.request_interview(match.match_id, starts_at="2026-12-08 11:00")
        done = orch.complete_interview(iv["counters"]["interview_id"], outcome="yes")
        assert done["status"] == "ok"
        assert done["chain"]["counters"]["scheduled"]
        # auto_advance_pipeline is off -> a task asks the specialist
        assert any(t["kind"] == "confirm_stage_change" for t in ctx.state.open_tasks())

    def test_placement_chain_30_60_90(self, orch, ctx, client):
        out = orch.confirm_placement(client.client_id, job_id="job_x")
        assert out["status"] == "ok"
        markers = sorted(f.days_marker for f in ctx.crm.list_followups(client.client_id)
                         if f.kind == "placement_checkin")
        assert markers == [30, 60, 90]

    def test_due_followups_are_sent_once(self, orch, ctx, client):
        from datetime import datetime, timedelta, timezone
        from app.core.models import FollowUp
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        ctx.crm.save_followup(FollowUp(
            followup_id="fu_due1", client_id=client.client_id, kind="post_interview",
            due_at=past, days_marker=1, job_id="job_x", status="pending",
            dedupe_key="test:due1", created_at=past))
        first = orch.followup.run({"reason": "scheduled", "as_of": "2026-12-01"}).as_dict()
        second = orch.followup.run({"reason": "scheduled", "as_of": "2026-12-02"}).as_dict()
        assert first["counters"]["sent"] == 1
        assert second["counters"]["sent"] == 0     # already answered/sent


class TestFailureIsolation:
    def test_a_failing_flow_does_not_touch_other_records(self, orch, ctx, client):
        before = len(ctx.crm.list_clients())
        result = orch.cv.run({"client_id": "cl_does_not_exist", "reason": "t"}).as_dict()
        assert result["status"] == "failed"
        assert len(ctx.crm.list_clients()) == before
        assert ctx.audit.verify_chain()[0]

    def test_failures_are_dead_lettered_and_notifiable(self, orch, ctx):
        result = orch.cv.run({"client_id": "cl_missing", "reason": "t"}).as_dict()
        assert result["detail"].get("dead_letter_id")
        assert ctx.state.dead_letters()
        assert any(t["kind"] == "flow_error" for t in ctx.state.open_tasks())
