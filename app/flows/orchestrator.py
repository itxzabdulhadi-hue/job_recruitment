"""The orchestrator: one place where flows are triggered and chained.

Flows stay independent modules; this class owns the *wiring* so that:
  * Flow A hands off to B and C without importing them;
  * a scheduler can fire daily batches;
  * the specialist's approval action (approve match -> Flow D -> Flow E) is a
    single method call;
  * the CLI, the HTTP server and the n8n workflow all drive the same code path.

Every public method returns plain dicts so it can be serialised straight to HTTP.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable

from app.core.audit import AuditLog
from app.core.context import AppContext
from app.core.models import Client, Match
from app.flows.a_intake import IntakeFlow
from app.flows.b_cv import CVFlow
from app.flows.c_matching import MatchingFlow
from app.flows.d_outreach import OutreachFlow
from app.flows.e_interview import InterviewFlow
from app.flows.f_followup import FollowUpFlow
from app.flows.sheets_sync import SheetsProjector

log = logging.getLogger("jpa.orchestrator")


class Orchestrator:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.intake = IntakeFlow(ctx)
        self.cv = CVFlow(ctx)
        self.matching = MatchingFlow(ctx)
        self.outreach = OutreachFlow(ctx)
        self.interview = InterviewFlow(ctx)
        self.followup = FollowUpFlow(ctx)
        self.sheets = SheetsProjector(ctx)
        self._dispatch: dict[str, Callable[[dict[str, Any]], Any]] = {
            "A_intake": lambda p: self.intake.run(p["form"], downstream=self._downstream),
            "B_cv": lambda p: self.cv.run(p),
            "C_matching": lambda p: self.matching.run(p),
            "D_outreach": lambda p: self.outreach.run(p),
            "E_interview": lambda p: self.interview.run(p),
            "F_followup": lambda p: self.followup.run(p),
        }

    # ------------------------------------------------------------- dispatch
    def _downstream(self, flow: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = self._dispatch[flow](payload)
        return result.as_dict() if hasattr(result, "as_dict") else dict(result)

    def dispatch(self, flow: str, payload: dict[str, Any]) -> dict[str, Any]:
        if flow not in self._dispatch:
            return {"status": "failed", "error": f"unknown flow {flow}"}
        result = self._dispatch[flow](payload)
        return result.as_dict() if hasattr(result, "as_dict") else dict(result)

    # ------------------------------------------------------- entry points
    def on_form_submission(self, form_payload: dict[str, Any]) -> dict[str, Any]:
        """The single success criterion of the spec starts here."""
        return self.intake.run(form_payload, downstream=self._downstream).as_dict()

    def on_client_updated(self, client_id: str) -> dict[str, Any]:
        """Re-run CV if the CV-relevant subset changed; re-match if profile changed."""
        client = self.ctx.crm.get_client(client_id)
        if not client:
            return {"status": "failed", "error": f"client {client_id} not found"}
        out: dict[str, Any] = {"client_id": client_id, "steps": []}
        cv_result = self.cv.run({"client_id": client_id, "reason": "client.updated"})
        out["steps"].append({"flow": "B_cv", **cv_result.as_dict()})
        if cv_result.status in {"ok", "duplicate"}:
            match_result = self.matching.run({"client_id": client_id,
                                              "reason": "client.updated"})
            out["steps"].append({"flow": "C_matching", **match_result.as_dict()})
        out["status"] = "ok" if all(s["status"] in {"ok", "duplicate"}
                                    for s in out["steps"]) else "partial"
        return out

    def approve_match(self, match_id: str, *, actor: str | None = None,
                      note: str = "", employer_email: str = "",
                      send_employer_email: bool | None = None) -> dict[str, Any]:
        """Human decision -> Flow D (and optionally Flow E later)."""
        actor = actor or self.ctx.specialist_email
        match = self.ctx.crm.get_match(match_id)
        if not match:
            return {"status": "failed", "error": f"match {match_id} not found"}
        client = self.ctx.crm.get_client(match.client_id)
        if client is None:
            return {"status": "failed", "error": f"client {match.client_id} not found"}

        # deliberately re-checked here: approval never bypasses consent/privacy
        if self.ctx.cfg.get("privacy.require_consent_before_sharing", True) \
                and not client.consent_share_cv:
            self.ctx.audit.record("approval.blocked_no_consent", entity="match",
                                  entity_id=match_id, status="blocked",
                                  actor=actor, detail={"client": client.client_code})
            return {"status": "blocked", "reason": "consent_missing",
                    "message": "Client has not consented to CV sharing.",
                    "client_code": client.client_code}

        # A CV is a precondition for submitting a candidate: make approval produce
        # it rather than failing the outreach flow on a missing document.
        if not client.cv_document_id:
            cv_run = self.cv.run({"client_id": client.client_id, "reason": "pre_outreach"})
            self.ctx.audit.record("approval.cv_prepared", entity="client",
                                  entity_id=client.client_id,
                                  detail={"flow_status": cv_run.status})
            if cv_run.status not in {"ok", "duplicate"}:
                return {"status": "failed", "reason": "cv_generation_failed",
                        "message": "Could not generate the CV required for outreach.",
                        "match_id": match_id, "cv": cv_run.as_dict()}
            client = self.ctx.crm.get_client(client.client_id) or client

        first = self.ctx.state.record_decision(match_id, "approved", actor, note)
        match.status = "approved"
        self.ctx.crm.save_match(match)
        if client.pipeline_stage in {"new_intake", "cv_ready", "matching"}:
            self.ctx.crm.update_client(client.client_id, {"pipeline_stage": "shortlisted"})
            self.ctx.audit.record("pipeline.advanced", entity="client",
                                  entity_id=client.client_id,
                                  detail={"to": "shortlisted", "auto": True,
                                          "reason": "specialist_approved_match"})
        self.ctx.audit.record("approval.match_approved", entity="match",
                              entity_id=match_id, actor=actor,
                              detail={"score": match.score, "note": note,
                                      "first_time": first})
        # close the specialist's approval task once every listed match is decided
        for task in self.ctx.state.open_tasks(kind="approve_matches"):
            payload = task.get("payload") or {}
            listed = payload.get("match_ids") if isinstance(payload, dict) else None
            if listed and match_id in listed and all(
                    (self.ctx.state.decision_for(m) or {}).get("decision") for m in listed):
                self.ctx.state.resolve_task(task["id"])

        payload = {"match_id": match_id, "employer_email": employer_email,
                   "trigger": "match.approved"}
        if send_employer_email is not None:
            payload["force"] = send_employer_email
        result = self.outreach.run(payload, actor=actor).as_dict()
        return {"status": result.get("status"), "outreach": result,
                "match_id": match_id, "decision": "approved"}

    def decline_match(self, match_id: str, *, actor: str | None = None,
                      note: str = "") -> dict[str, Any]:
        actor = actor or self.ctx.specialist_email
        match = self.ctx.crm.get_match(match_id)
        if not match:
            return {"status": "failed", "error": f"match {match_id} not found"}
        self.ctx.state.record_decision(match_id, "declined", actor, note)
        match.status = "declined"
        self.ctx.crm.save_match(match)
        self.ctx.audit.record("approval.match_declined", entity="match",
                              entity_id=match_id, actor=actor, detail={"note": note})
        self.sheets.project(["Matches", "Pipeline"])
        return {"status": "ok", "match_id": match_id, "decision": "declined"}

    def request_interview(self, match_id: str, *, starts_at: str = "",
                          employer_email: str = "", location: str = "") -> dict[str, Any]:
        return self.interview.run({
            "match_id": match_id, "starts_at": starts_at,
            "employer_email": employer_email, "location": location,
            "trigger": "interview.requested",
        }).as_dict()

    def complete_interview(self, interview_id: str, *, outcome: str = "yes",
                           note: str = "") -> dict[str, Any]:
        interviews = [i for c in self.ctx.crm.list_clients()
                      for i in self.ctx.crm.list_interviews(c.client_id)]
        iv = next((i for i in interviews if i.interview_id == interview_id), None)
        if not iv:
            return {"status": "failed", "error": "interview not found"}
        iv.status = "completed"
        self.ctx.crm.save_interview(iv)
        self.ctx.audit.record("interview.completed", entity="interview",
                              entity_id=interview_id, detail={"outcome": outcome})
        chain = self.followup.run({"reason": "interview_completed", "interview_id": interview_id,
                                   "client_id": iv.client_id, "match_id": iv.match_id})
        # record the immediate outcome against the day-1 check-in
        result = {"chain": chain.as_dict()}
        if outcome:
            fu = next((f for f in self.ctx.crm.list_followups(iv.client_id)
                       if f.kind == "post_interview" and f.status == "pending"), None)
            if fu:
                result["outcome"] = self.followup.record_outcome(
                    fu.followup_id, outcome, source="specialist", note=note)
        return {"status": "ok", **result}

    def confirm_placement(self, client_id: str, *, job_id: str,
                          actor: str | None = None) -> dict[str, Any]:
        actor = actor or self.ctx.specialist_email
        self.ctx.crm.update_client(client_id, {"pipeline_stage": "placed"})
        self.ctx.audit.record("placement.confirmed", entity="client",
                              entity_id=client_id, actor=actor,
                              detail={"job_id": job_id})
        chain = self.followup.run({"reason": "placement_confirmed", "client_id": client_id,
                                   "job_id": job_id})
        self.sheets.project(["Pipeline", "Outcomes"])
        return {"status": "ok", "chain": chain.as_dict()}

    def record_outcome(self, followup_id: str, outcome: str, *,
                       source: str = "specialist", note: str = "") -> dict[str, Any]:
        return self.followup.record_outcome(followup_id, outcome, source=source, note=note)

    # ------------------------------------------------------------- schedules
    def daily_run(self, *, as_of: str | None = None) -> dict[str, Any]:
        """Nightly job: re-match every active client, sweep follow-ups, refresh sheets."""
        as_of = as_of or datetime.now(timezone.utc).date().isoformat()
        matching = self.matching.run({"reason": "scheduled", "as_of": as_of}).as_dict()
        followups = self.followup.run({"reason": "scheduled", "as_of": as_of}).as_dict()
        sheets = self.sheets.project(["Clients", "Matches", "Pipeline", "Outcomes",
                                      "AuditTrail"])
        report = self.sheets.outcome_report()
        self.ctx.audit.record("scheduler.daily_complete", entity="scheduler",
                              detail={"as_of": as_of, "report": report})
        return {"as_of": as_of, "matching": matching, "followups": followups,
                "sheets": {k: v.get("row_count") for k, v in sheets.items()},
                "report": report}

    def replay_dead_letters(self, limit: int = 25) -> dict[str, Any]:
        """Retry parked payloads. This is how 'never silently drop data' is real."""
        results = []
        for row in self.ctx.state.due_dead_letters(limit):
            flow = row["flow"]
            payload = row["payload"]
            try:
                if flow == "A_intake":
                    res = self.intake.run(payload.get("answers") or payload, downstream=self._downstream,
                                          idem_key=payload.get("idem_key")).as_dict()
                elif flow in self._dispatch:
                    res = self.dispatch(flow, payload)
                else:
                    res = {"status": "failed", "error": f"no handler for {flow}"}
                if res.get("status") in {"ok", "duplicate"}:
                    self.ctx.state.resolve_dead_letter(row["id"])
                    action = "resolved"
                else:
                    action = self.ctx.state.bounce_dead_letter(
                        row["id"], res.get("error") or "retry failed")
                results.append({"dead_letter_id": row["id"], "flow": flow,
                                "action": action, "result_status": res.get("status")})
            except Exception as exc:  # noqa: BLE001
                action = self.ctx.state.bounce_dead_letter(row["id"], str(exc))
                results.append({"dead_letter_id": row["id"], "flow": flow,
                                "action": action, "error": str(exc)})
        self.ctx.audit.record("scheduler.dlq_replay", entity="scheduler",
                              detail={"processed": len(results)})
        return {"processed": len(results), "results": results}

    # ---------------------------------------------------------------- views
    def dashboard(self) -> dict[str, Any]:
        clients = self.ctx.crm.list_clients()
        matches = self.ctx.crm.list_matches()
        return {
            "mode": self.ctx.mode,
            "report": self.sheets.outcome_report(),
            "clients": [{
                "client_id": c.client_id, "client_code": c.client_code,
                "full_name": c.full_name, "email": c.email, "location": c.location,
                "stage": c.pipeline_stage, "consent": c.consent_share_cv,
                "cv_version": c.cv_version, "skills": c.skills,
                "availability": c.availability,
                "match_count": sum(1 for m in matches if m.client_id == c.client_id),
                "top_match": max((m.score for m in matches if m.client_id == c.client_id),
                                 default=0),
            } for c in clients],
            "matches": [{
                "match_id": m.match_id, "client_code": m.client_code,
                "client_name": m.client_name, "job_title": m.job_title,
                "employer_name": m.employer_name, "location": m.location,
                "score": m.score, "band": m.band, "status": m.status,
                "cert_away": m.certification_away, "job_url": m.job_url,
                "reasons": m.reasons, "gaps": m.gaps,
            } for m in sorted(matches, key=lambda x: -x.score)],
            "tasks": [
                {**t, "payload": t.get("payload")} for t in self.ctx.state.open_tasks()
            ],
            "runs": self.ctx.state.runs(20),
            "dead_letters": self.ctx.state.dead_letters(),
            "counters": self.ctx.state.counts(),
            "audit_chain_ok": self.ctx.audit.verify_chain(),
        }

    def approvals_for(self, client_id: str) -> list[dict[str, Any]]:
        out = []
        for m in self.ctx.crm.list_matches(client_id):
            if m.status == "recommended":
                out.append({"match_id": m.match_id, "job_title": m.job_title,
                            "employer_name": m.employer_name, "score": m.score,
                            "band": m.band, "reasons": m.reasons, "gaps": m.gaps,
                            "cert_away": m.certification_away})
        return out
