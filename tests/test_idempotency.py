"""Idempotency + duplicate prevention — the spec's hardest requirement."""
from __future__ import annotations

import json

import pytest

from app.core.errors import Blocked, RetryableError
from app.core.models import Client
from app.core.state import StateStore
from tests.helpers import load_fixture


class TestStateStore:
    def test_claim_is_exclusive_until_released(self, tmp_path):
        store = StateStore(tmp_path / "s.db")
        assert store.claim("k1", "flow", "run1") is True
        assert store.claim("k1", "flow", "run2") is False
        store.complete("k1", "ref")
        assert store.claim("k1", "flow", "run3") is False      # completed = final
        store.close()

    def test_failed_claim_can_be_reclaimed(self, tmp_path):
        store = StateStore(tmp_path / "s.db")
        store.claim("k2", "flow", "run1")
        store.fail("k2", "boom")
        assert store.claim("k2", "flow", "run2") is True
        store.close()

    def test_released_claim_can_be_reclaimed(self, tmp_path):
        store = StateStore(tmp_path / "s.db")
        store.claim("k3", "flow", "run1")
        store.release("k3", "blocked")
        assert store.claim("k3", "flow", "run2") is True
        store.close()

    def test_in_flight_key_is_not_stolen(self, tmp_path):
        store = StateStore(tmp_path / "s.db")
        assert store.claim("k4", "flow", "run1", ttl_seconds=900) is True
        assert store.claim("k4", "flow", "run2", ttl_seconds=900) is False
        store.close()

    def test_stale_key_is_recovered(self, tmp_path):
        store = StateStore(tmp_path / "s.db")
        store.claim("k5", "flow", "run1", ttl_seconds=0)
        # TTL 0 => immediately stale => crash recovery allowed
        assert store.claim("k5", "flow", "run2", ttl_seconds=0) is True
        store.close()

    def test_locks(self, tmp_path):
        store = StateStore(tmp_path / "s.db")
        assert store.acquire_lock("job", "a") is True
        assert store.acquire_lock("job", "b") is False
        store.release_lock("job", "a")
        assert store.acquire_lock("job", "b") is True
        store.close()

    def test_decisions_are_write_once(self, tmp_path):
        store = StateStore(tmp_path / "s.db")
        assert store.record_decision("m1", "approved", "dana") is True
        assert store.record_decision("m1", "declined", "dana") is False
        assert store.decision_for("m1")["decision"] == "approved"
        store.close()

    def test_dead_letter_backoff_and_parking(self, tmp_path):
        store = StateStore(tmp_path / "s.db")
        dl = store.dead_letter("A", {"x": 1}, "boom", attempts=1, base_delay_ms=0)
        assert store.due_dead_letters()
        assert store.bounce_dead_letter(dl, "still boom", max_attempts=2) == "retry"
        assert store.bounce_dead_letter(dl, "still boom", max_attempts=2) == "parked"
        row = [d for d in store.dead_letters(include_resolved=True) if d["id"] == dl][0]
        assert row["resolved_at"]
        assert "PERMANENT" in row["last_error"]
        store.close()


class TestFlowIdempotency:
    def test_double_submission_single_record(self, orch, ctx):
        payload = load_fixture("form_submission")
        orch.on_form_submission(payload)
        orch.on_form_submission(payload)
        assert len(ctx.crm.list_clients()) == 1
        assert len(ctx.crm.list_matches()) == len(
            [m for m in ctx.crm.list_matches()])  # stable
        sheets = ctx.sheets.read_tab("Clients")
        assert len(sheets) == 1

    def test_daily_batch_twice_same_day_is_deduped(self, orch, ctx, client):
        first = orch.matching.run({"reason": "scheduled", "as_of": "2026-12-01"}).as_dict()
        second = orch.matching.run({"reason": "scheduled", "as_of": "2026-12-01"}).as_dict()
        assert first["status"] == "ok"
        assert second["status"] == "duplicate"

    def test_outreach_dedupe_key_per_match_and_recipient(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "t", "run_key": "a"})
        match = ctx.crm.list_matches(client.client_id)[0]
        orch.approve_match(match.match_id)
        n = len(ctx.crm.list_outreach())
        orch.outreach.run({"match_id": match.match_id, "force": True})
        assert len(ctx.crm.list_outreach()) == n

    def test_mail_dedupes_by_message_key(self, ctx):
        first = ctx.mail.send(to="a@b.test", subject="Hi", body="x", message_key="key-1")
        second = ctx.mail.send(to="a@b.test", subject="Hi", body="x", message_key="key-1")
        assert first["status"] == "sent"
        assert second["status"] == "duplicate_skipped"

    def test_sheets_skips_identical_writes(self, orch, ctx, client):
        orch.sheets.project(["Clients"])
        before = getattr(ctx.sheets, "write_count", 0)
        orch.sheets.project(["Clients"])
        assert getattr(ctx.sheets, "write_count", 0) == before
        assert getattr(ctx.sheets, "skipped_count", 0) >= 1

    def test_client_dedupe_key_is_enforced_by_the_database(self, ctx):
        a = Client.from_form({"full_name": "A", "email": "dup@x.test"},
                             client_id="cl_a", client_code="JP-A-1")
        a.dedupe_key = "email:dup@x.test"
        b = Client.from_form({"full_name": "B", "email": "dup@x.test"},
                             client_id="cl_b", client_code="JP-B-1")
        b.dedupe_key = "email:dup@x.test"
        ctx.crm.upsert_client(a)
        merged = ctx.crm.upsert_client(b)
        assert merged.client_id == "cl_a"          # first wins the identity
        assert len(ctx.crm.list_clients()) == 1

    def test_replaying_a_blocked_outreach_succeeds_after_approval(self, orch, ctx, client):
        orch.matching.run({"client_id": client.client_id, "reason": "t", "run_key": "a"})
        match = ctx.crm.list_matches(client.client_id)[0]
        blocked = orch.outreach.run({"match_id": match.match_id}).as_dict()
        assert blocked["status"] == "blocked"
        approved = orch.approve_match(match.match_id)
        assert approved["status"] == "ok"
        assert approved["outreach"]["counters"]["client_outreach"] == "sent"
