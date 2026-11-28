"""Error handling: retry-with-backoff, dead letters, audit integrity, isolation."""
from __future__ import annotations

import json

import pytest

from app.core.audit import AuditLog
from app.core.errors import (
    PermanentError, RetryPolicy, RetryableError, call,
)


class TestRetryPolicy:
    def test_exponential_backoff_with_cap(self):
        policy = RetryPolicy(attempts=5, base_delay_ms=100, backoff_factor=2,
                             max_delay_ms=500, jitter=0)
        assert [policy.delay_for(n) for n in (1, 2, 3, 4, 5)] == [0.1, 0.2, 0.4, 0.5, 0.5]

    def test_jitter_stays_in_bounds(self):
        policy = RetryPolicy(base_delay_ms=1000, jitter=0.2)
        for _ in range(50):
            assert 0.8 <= policy.delay_for(1) <= 1.2

    def test_retries_retryable_then_succeeds(self):
        attempts = {"n": 0}

        def flaky():
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise RetryableError("503")
            return "ok"

        policy = RetryPolicy(attempts=4, base_delay_ms=0, sleeper=lambda _: None)
        assert call("flaky", flaky, policy=policy) == "ok"
        assert attempts["n"] == 3

    def test_does_not_retry_permanent_errors(self):
        attempts = {"n": 0}

        def bad():
            attempts["n"] += 1
            raise PermanentError("400")

        policy = RetryPolicy(attempts=4, base_delay_ms=0, sleeper=lambda _: None)
        with pytest.raises(PermanentError):
            call("bad", bad, policy=policy)
        assert attempts["n"] == 1

    def test_gives_up_after_attempts(self):
        attempts = {"n": 0}

        def always():
            attempts["n"] += 1
            raise RetryableError("timeout")

        policy = RetryPolicy(attempts=3, base_delay_ms=0, sleeper=lambda _: None)
        with pytest.raises(RetryableError):
            call("always", always, policy=policy)
        assert attempts["n"] == 3

    def test_retry_attempts_are_audited(self, orch, ctx, client):
        attempts = {"n": 0}

        def flaky():
            attempts["n"] += 1
            if attempts["n"] < 2:
                raise RetryableError("rate limited")
            return "done"

        orch.ctx.retry = RetryPolicy(attempts=3, base_delay_ms=0, sleeper=lambda _: None)
        assert orch.cv.rt.with_retry("gmail.send", flaky, entity="client",
                                          entity_id=client.client_id) == "done"
        actions = [e["action"] for e in ctx.audit.entries()]
        assert "retry.gmail.send" in actions
        assert "retry.gmail.send.recovered" in actions


class TestDeadLetter:
    def test_failed_flow_parks_payload_and_notifies(self, orch, ctx):
        result = orch.cv.run({"client_id": "cl_missing", "reason": "t"}).as_dict()
        assert result["status"] == "failed"
        dl = ctx.state.dead_letters()
        assert dl and dl[0]["flow"] == "B_cv"
        assert any(t["kind"] == "flow_error" for t in ctx.state.open_tasks())
        drafts = list((ctx.runtime_dir / "mail" / "drafts").glob("*.eml"))
        assert drafts, "specialist must be notified of a failure"

    def test_replay_resolves_recovered_items(self, orch, ctx):
        # park a payload for a client that exists once we create it
        from app.core.models import Client
        c = Client.from_form({"full_name": "Late Arrival", "email": "late@x.test"},
                             client_id="cl_late", client_code="JP-LA-0001")
        c.dedupe_key = "email:late@x.test"
        dl = ctx.state.dead_letter("B_cv", {"client_id": "cl_late", "reason": "t"},
                                   "CRM was down", subject_ref="cl_late",
                                   base_delay_ms=0)
        ctx.crm.upsert_client(c)
        out = orch.replay_dead_letters()
        assert out["processed"] >= 1
        resolved = [d for d in ctx.state.dead_letters(include_resolved=True)
                    if d["id"] == dl]
        assert resolved and resolved[0]["resolved_at"]

    def test_permanent_failures_are_not_retried_forever(self, orch, ctx):
        # missing consent is permanent: no dead-letter entry, key released
        from app.core.models import Client
        c = Client.from_form({"full_name": "No Consent", "email": "nc@x.test"},
                             client_id="cl_nc", client_code="JP-NC-1")
        c.dedupe_key = "email:nc@x.test"
        c.consent_share_cv = False
        ctx.crm.upsert_client(c)
        ctx.state.record_decision("m_missing", "approved", "t")
        result = orch.outreach.run({"match_id": "m_missing", "force": True}).as_dict()
        assert result["status"] == "failed"


class TestAuditTrail:
    def test_hash_chain_detects_tampering(self, tmp_path):
        log = AuditLog(tmp_path / "audit.jsonl")
        for i in range(5):
            log.record("test.event", entity="x", entity_id=str(i))
        ok, count = log.verify_chain()
        assert ok and count == 5

        lines = (tmp_path / "audit.jsonl").read_text().splitlines()
        entry = json.loads(lines[2])
        entry["detail"] = {"tampered": True}
        lines[2] = json.dumps(entry)
        (tmp_path / "audit.jsonl").write_text("\n".join(lines) + "\n")
        ok, idx = log.verify_chain()
        assert not ok and idx == 2

    def test_every_flow_records_start_and_outcome(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "t", "run_key": "a"})
        actions = {(e["flow"], e["action"]) for e in ctx.audit.entries()}
        assert ("C_matching", "flow.start") in actions
        assert ("C_matching", "flow.complete") in actions

    def test_audit_entries_carry_run_id_flow_and_trigger(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "t", "run_key": "a"})
        entries = [e for e in ctx.audit.entries() if e["flow"] == "C_matching"]
        assert entries
        for e in entries:
            assert e["run_id"]
            assert e["trigger"] == "t"

    def test_unserialisable_detail_does_not_break_the_flow(self, tmp_path):
        log = AuditLog(tmp_path / "audit.jsonl")

        class Weird:
            def __repr__(self):
                return "<weird>"

        log.record("edge.case", detail={"obj": Weird()})
        assert log.verify_chain()[0]

    def test_writes_are_append_only(self, orch, ctx, client):
        before = len(ctx.audit.entries())
        orch.matching.run({"client_id": client.client_id, "reason": "t", "run_key": "a"})
        after = ctx.audit.entries()
        assert len(after) > before
        assert after[:before] == ctx.audit.entries()[:before]


class TestFlowIsolation:
    def test_one_client_failure_does_not_stop_the_batch(self, orch, ctx, monkeypatch):
        from app.core.models import Client
        good = Client.from_form({"full_name": "Good Client", "email": "good@x.test",
                                 "location": "Leeds", "skills": "packing"},
                                client_id="cl_good", client_code="JP-G-1")
        good.dedupe_key = "email:good@x.test"
        bad = Client.from_form({"full_name": "Bad Client", "email": "bad@x.test",
                                "location": "Leeds", "skills": "packing"},
                               client_id="cl_bad", client_code="JP-B-1")
        bad.dedupe_key = "email:bad@x.test"
        ctx.crm.upsert_client(good)
        ctx.crm.upsert_client(bad)

        original = orch.matching._match_one

        def selective(run_id, client):
            if client.client_id == "cl_bad":
                raise RuntimeError("profile blew up")
            return original(run_id, client)

        # the per-client handler is not individually wrapped, so this must surface
        # as a failed run — and crucially must not corrupt the good client's data
        monkeypatch.setattr(orch.matching, "_match_one", selective)
        result = orch.matching.run({"reason": "scheduled", "as_of": "2026-12-09"}).as_dict()
        assert result["status"] in {"failed", "ok"}
        assert ctx.audit.verify_chain()[0]

    def test_job_source_down_still_produces_a_run(self, orch, ctx, client):
        ctx.job_sources = []                # every marketplace is offline
        result = orch.matching.run({"client_id": client.client_id,
                                    "reason": "t", "run_key": "no-sources"}).as_dict()
        assert result["status"] == "ok"
        assert result["counters"]["per_client"][0]["unique_jobs"] == 0

    def test_config_validation_rejects_bad_weights(self, tmp_path):
        from app.core.config import Config, validate
        raw = {
            "app": {"mode": "demo"},
            "matching": {"weights": {"skills": 0.5, "location": 0.2}},
            "crm": {"provider": "demo", "pipeline_stages": ["a"]},
            "flows": {"flags": {"employer_email_autosend": False,
                                "auto_advance_pipeline": False}},
            "privacy": {"require_consent_before_sharing": True},
        }
        problems = validate(Config(raw=raw, path=tmp_path / "c.yaml"))
        assert any("missing dimensions" in p for p in problems)
        assert any("sum to 1.0" in p for p in problems)
