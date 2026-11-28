"""Privacy + consent: no CV leaves the building without evidence of consent."""
from __future__ import annotations

import pytest

from app.core.errors import ConsentError
from app.core.models import Client
from tests.helpers import load_fixture


def _client(ctx, *, consent: bool, barriers: str = "", **over) -> Client:
    answers = ctx.forms.normalize_submission(load_fixture("form_submission"))
    answers["consent_share_cv"] = consent
    answers.update(over)
    c = Client.from_form(answers, client_id="cl_p", client_code="JP-P-0001")
    c.dedupe_key = f"email:{c.email_normalized}"
    c.barriers = barriers or c.barriers
    return ctx.crm.upsert_client(c)


def _match_for(ctx, client):
    """A match that already exists — e.g. created before consent was withdrawn.

    Matching itself now refuses a non-consenting client (see
    TestMatchingConsentGate), so the gate has to be exercised on a row that is
    already in the CRM: that is exactly the withdrawal case in the wild.
    """
    from app.core.models import Match
    return ctx.crm.save_match(Match(
        match_id="m_existing_consent_case", client_id=client.client_id,
        client_code=client.client_code, client_name=client.full_name,
        job_id="job_x", job_title="Warehouse Operative",
        employer_name="Bright Logistics", score=80.0, band="strong",
        status="recommended", reasons=["fixture"], gaps=[],
        scored_at="2026-11-28T00:00:00Z"))


class TestConsentGate:
    def test_gmail_connector_refuses_employer_mail_without_approval_token(self, ctx):
        from app.connectors.mail import Gmail
        gmail = Gmail(credentials=None, sender="x@y.z")
        with pytest.raises(ConsentError):
            gmail.send(to="employer@corp.test", subject="CV", body="hi",
                       employer_facing=True, draft=False)

    def test_outreach_refused_without_consent(self, orch, ctx):
        client = _client(ctx, consent=False)
        match = _match_for(ctx, client)
        ctx.state.record_decision(match.match_id, "approved", "tester")
        match.status = "approved"
        ctx.crm.save_match(match)
        result = orch.outreach.run({"match_id": match.match_id, "force": True}).as_dict()
        assert result["status"] == "failed"
        assert "consented" in result["error"].lower()
        # audit trail records the refusal
        assert any(e["action"] == "outreach.blocked_no_consent"
                   for e in ctx.audit.entries())

    def test_approve_match_refuses_without_consent(self, orch, ctx):
        client = _client(ctx, consent=False)
        match = _match_for(ctx, client)
        result = orch.approve_match(match.match_id)
        assert result["status"] == "blocked"
        assert result["reason"] == "consent_missing"
        assert ctx.state.decision_for(match.match_id) is None


class TestPIIHandling:
    def test_barriers_never_reach_the_cv(self, orch, ctx):
        client = _client(ctx, consent=True, barriers="History of anxiety; step-free access needed")
        orch.cv.run({"client_id": client.client_id, "reason": "t"})
        doc = ctx.crm.list_documents(client.client_id)[0]
        html_text = __import__("pathlib").Path(doc["path"]).with_suffix(".html").read_text()
        assert "anxiety" not in html_text.lower()
        assert "step-free" not in html_text.lower()

    def test_barriers_never_reach_the_employer_email(self, orch, ctx):
        client = _client(ctx, consent=True, barriers="Confidential: caring duties")
        orch.matching.run({"client_id": client.client_id, "reason": "t", "run_key": "a"})
        match = ctx.crm.list_matches(client.client_id)[0]
        orch.approve_match(match.match_id)
        from email import message_from_bytes, policy
        found = []
        for p in (ctx.runtime_dir / "mail").rglob("*.eml"):
            msg = message_from_bytes(p.read_bytes(), policy=policy.default)
            body = msg.get_body(preferencelist=("plain",))
            found.append((body.get_content() if body else "").lower())
        assert all("caring duties" not in b for b in found)

    def test_audit_redacts_pii(self, orch, ctx, client):
        ctx.audit.record("test.pii", entity="client", entity_id=client.client_id,
                         detail={"email": client.email, "phone": client.phone,
                                 "safe": "kept"})
        entry = ctx.audit.entries()[-1]
        assert entry["detail"]["email"] == "«redacted»"
        assert entry["detail"]["phone"] == "«redacted»"
        assert entry["detail"]["safe"] == "kept"

    def test_sheets_can_redact_sensitive_columns(self, orch, ctx):
        client = _client(ctx, consent=True)
        rows = orch.sheets._clients_rows()
        row = next(r for r in rows if r["Client ID"] == client.client_id)
        assert "Barriers" not in row
        assert row["Consent Status"] == "CONSENTED"

    def test_withdrawn_consent_blocks_subsequent_outreach(self, orch, ctx):
        client = _client(ctx, consent=True)
        orch.matching.run({"client_id": client.client_id, "reason": "t", "run_key": "a"})
        match = ctx.crm.list_matches(client.client_id)[0]
        orch.approve_match(match.match_id)
        ctx.crm.update_client(client.client_id, {"consent_share_cv": False})
        ctx.state.record_decision(match.match_id + "_2", "approved", "t")
        second = orch.approve_match(match.match_id)
        assert second["status"] in {"blocked", "failed"}
