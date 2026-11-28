"""Flow F — Follow-up & Outcomes.

Triggers:
  * `schedule:daily` — sweeps due follow-ups and reminder emails
  * `interview.completed` / `placement.confirmed` — schedules the milestone chain
    30/60/90 days out

Actions:
  1. send due check-ins (client + employer) through Gmail
  2. capture the outcome (a reply, or the specialist marking it in the CRM)
  3. update the CRM pipeline stage — only promoted automatically when
     `flows.flags.auto_advance_pipeline` is true; otherwise a task is opened for
     the specialist (placement is a human decision)
  4. regenerate the Sheets Outcomes + Pipeline reports
  5. schedule the next milestone in the chain

Nothing here decides a placement: outcomes are recorded, not inferred.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.context import AppContext
from app.core.models import FollowUp, Job, Match, now_iso
from app.flows.base import FlowResult, FlowRuntime, flow_enabled
from app.flows.sheets_sync import SheetsProjector

log = logging.getLogger("jpa.flow.f")
FLOW = "F_followup"

OUTCOME_WORDS = {
    "yes": {"yes", "y", "got it", "offer", "offered", "accepted", "success", "hired"},
    "no": {"no", "n", "rejected", "unsuccessful", "declined", "not this time"},
    "waiting": {"waiting", "pending", "still waiting", "no news", "heard nothing"},
}


class FollowUpFlow:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.rt = FlowRuntime(ctx)

    # ------------------------------------------------------------------ entry
    def run(self, payload: dict[str, Any]) -> FlowResult:
        mode = payload.get("reason", "scheduled")
        key = payload.get("run_key") or (
            f"F_followup:{mode}:{(payload.get('as_of') or datetime.now(timezone.utc).date().isoformat())[:10]}"
            + (f":{payload.get('interview_id')}" if payload.get("interview_id") else "")
            + (f":{payload.get('client_id')}" if payload.get("client_id") else "")
        )

        def body(run_id: str) -> dict[str, Any]:
            if mode == "interview_completed":
                return self._schedule_chain(run_id, payload)
            if mode == "placement_confirmed":
                return self._schedule_placement_chain(run_id, payload)
            return self._sweep(run_id, payload)

        return self.rt.run(FLOW, mode, key, body, subject_ref=payload.get("client_id") or "batch",
                           payload=payload, retry_on_failure=flow_enabled(self.ctx, FLOW))

    # --------------------------------------------------------------- sweeps
    def _sweep(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        counters: dict[str, Any] = {"due": 0, "sent": 0, "failed": 0, "skipped": 0}
        for f in self.ctx.crm.list_followups():
            if f.status != "pending" or not f.due_at:
                continue
            due = self._parse_dt(f.due_at)
            if due is None or due > now:
                continue
            counters["due"] += 1
            try:
                status = self._send_one(run_id, f)
                counters[status] = counters.get(status, 0) + 1
            except Exception as exc:  # noqa: BLE001 - one bad row must not stop the sweep
                counters["failed"] += 1
                self.ctx.audit.record("followup.send_error", entity="followup",
                                      entity_id=f.followup_id, status="error",
                                      detail={"error": str(exc)[:300]})
                self.ctx.state.add_task(
                    kind="followup_error", title=f"Follow-up failed: {f.kind}",
                    detail=str(exc), subject_ref=f.client_id,
                    dedupe_key=f"followup_error:{f.followup_id}")

        # outcome capture: anything answered since the last sweep
        counters["outcomes_captured"] = self._capture_outcomes()
        counters["sheets"] = {k: v.get("row_count") for k, v in
                              SheetsProjector(self.ctx).project(
                                  ["Outcomes", "Pipeline"]).items()}
        counters["result_ref"] = f"followups:{counters['due']}"
        return counters

    def _send_one(self, run_id: str, f: FollowUp) -> str:
        client = self.ctx.crm.get_client(f.client_id)
        if not client:
            return "skipped"
        job = self.ctx.crm.get_job(f.job_id) if f.job_id else None
        match = next((m for m in self.ctx.crm.list_matches(client.client_id)
                      if m.job_id == f.job_id), None)

        if f.kind == "interview_reminder":
            iv = next((i for i in self.ctx.crm.list_interviews(client.client_id)
                       if i.job_id == f.job_id and i.status == "scheduled"), None)
            if not iv or not client.email:
                return "skipped"
            outgoing = self.ctx.composer.interview_reminder(
                client, job, recipient=client.email,
                interview_date_human=iv.starts_at[:16].replace("T", " "),
                meet_link=iv.meet_link,
                hours_before=int(f.dedupe_key.rsplit(":", 1)[-1].rstrip("h")
                                 .replace("h", "") or 24) if f.dedupe_key else 24,
                interview_id=iv.interview_id)
        elif f.kind == "post_interview":
            outgoing = self.ctx.composer.checkin_client(client, job)
        elif f.kind == "post_outreach":
            employer_email = self._employer_email(match)
            if not employer_email or job is None:
                return "skipped"
            outgoing = self.ctx.composer.checkin_employer(client, job, recipient=employer_email)
        else:  # placement_checkin
            outgoing = self.ctx.composer.placement_checkin(
                client, job, days=f.days_marker or 30)

        sent = self.rt.with_retry(
            f"gmail.send.{f.kind}",
            lambda: self.ctx.mail.send(
                to=outgoing.to, subject=outgoing.subject, body=outgoing.body,
                draft=outgoing.draft, message_key=outgoing.message_key,
                employer_facing=outgoing.employer_facing),
            entity="followup", entity_id=f.followup_id)
        f.status = "sent"
        f.responses = {**(f.responses or {}), "sent_at": now_iso(),
                       "message_id": sent.get("id"), "channel_status": sent.get("status")}
        self.ctx.crm.save_followup(f)
        self.ctx.audit.record("followup.sent", entity="followup", entity_id=f.followup_id,
                              detail={"kind": f.kind, "to": outgoing.to,
                                      "status": sent.get("status"), "run_id": run_id})
        return "sent"

    # ------------------------------------------------------------- outcomes
    def _capture_outcomes(self) -> int:
        """Read replies recorded by the inbox poller / specialist and apply them."""
        captured = 0
        for f in self.ctx.crm.list_followups():
            if f.status != "sent" or f.outcome:
                continue
            outcome = self.ctx.artifacts.get(f"outcome:{f.followup_id}")
            if not outcome:
                continue
            self.record_outcome(f.followup_id, outcome, source="reply")
            captured += 1
        return captured

    def record_outcome(self, followup_id: str, outcome: str, *, source: str = "specialist",
                       note: str = "") -> dict[str, Any]:
        """Public: the specialist (or an inbound-reply parser) records an outcome."""
        outcome = self.normalize_outcome(outcome)
        f = next((x for x in self.ctx.crm.list_followups() if x.followup_id == followup_id), None)
        if not f:
            return {"ok": False, "error": "followup not found"}
        f.outcome = outcome
        f.status = "answered"
        f.responses = {**(f.responses or {}), "outcome": outcome, "source": source,
                       "note": note, "recorded_at": now_iso()}
        self.ctx.crm.save_followup(f)
        client = self.ctx.crm.get_client(f.client_id)
        self.ctx.audit.record("followup.outcome_recorded", entity="followup",
                              entity_id=followup_id,
                              detail={"outcome": outcome, "source": source, "kind": f.kind})

        promoted = None
        if client and outcome == "yes":
            promoted = self._promote(client, f)
        self.ctx.crm.log_event({
            "entity": "followup", "entity_id": followup_id, "action": "outcome_recorded",
            "payload": {"outcome": outcome, "source": source, "promoted_to": promoted},
        })
        SheetsProjector(self.ctx).project(["Outcomes", "Pipeline"])
        return {"ok": True, "outcome": outcome, "promoted_to": promoted,
                "followup": f.__dict__}

    def _promote(self, client, f: FollowUp) -> str | None:
        """Positive outcome -> next stage, but placement itself needs a human."""
        target = "interview_complete"
        if f.kind == "post_interview":
            target = "interview_complete"
        elif f.kind == "placement_checkin":
            target = "placed"
        if self.ctx.flag("auto_advance_pipeline"):
            self.ctx.crm.update_client(client.client_id, {"pipeline_stage": target})
            self.ctx.audit.record("pipeline.advanced", entity="client",
                                  entity_id=client.client_id,
                                  detail={"to": target, "reason": f.kind,
                                          "auto": True})
            return target
        self.ctx.state.add_task(
            kind="confirm_stage_change",
            title=f"Confirm outcome for {client.full_name}: {target}?",
            detail=(f"Follow-up '{f.kind}' came back positive ({f.outcome}). "
                    f"auto_advance_pipeline is off, so the pipeline stage is unchanged "
                    f"until you confirm."),
            subject_ref=client.client_id, priority="high",
            assignee=self.ctx.specialist_email,
            payload={"proposed_stage": target, "followup_id": f.followup_id},
            dedupe_key=f"stage_confirm:{client.client_id}:{target}")
        self.ctx.audit.record("pipeline.advance_proposed", entity="client",
                              entity_id=client.client_id,
                              detail={"to": target, "awaiting_human": True})
        return None

    @staticmethod
    def normalize_outcome(value: str) -> str:
        text = (value or "").strip().lower()
        for canonical, words in OUTCOME_WORDS.items():
            if text in words or any(w in text for w in words):
                return canonical
        return text or "unknown"

    # -------------------------------------------------------------- chains
    def _schedule_chain(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Post-interview: 1-day and 7-day check-ins, then the placement chain."""
        match_id = payload.get("match_id")
        match = self.ctx.crm.get_match(match_id) if match_id else None
        client = self.ctx.crm.get_client(payload.get("client_id") or
                                         (match.client_id if match else ""))
        if not client:
            return {"skipped": "no client"}
        days = self.ctx.cfg.get("flows.F_followup.post_interview_days", [1, 7]) or [1, 7]
        now = datetime.now(timezone.utc)
        created = []
        for d in days:
            fu = FollowUp(
                followup_id=f"fu_{client.client_id[-6:]}_pi{d}",
                client_id=client.client_id, kind="post_interview",
                due_at=(now + timedelta(days=int(d))).isoformat(timespec="seconds"),
                days_marker=int(d), job_id=match.job_id if match else "",
                status="pending",
                dedupe_key=f"post_interview:{match_id or client.client_id}:{d}",
                created_at=now_iso())
            self.ctx.crm.save_followup(fu)
            created.append(fu.followup_id)
        self.ctx.audit.record("followup.chain_scheduled", entity="client",
                              entity_id=client.client_id,
                              detail={"kind": "post_interview", "days": days,
                                      "run_id": run_id})
        return {"scheduled": created, "result_ref": client.client_id}

    def _schedule_placement_chain(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        client = self.ctx.crm.get_client(payload.get("client_id", ""))
        if not client:
            return {"skipped": "no client"}
        days = self.ctx.cfg.get("flows.F_followup.placement_checkin_days", [30, 60, 90])
        now = datetime.now(timezone.utc)
        created = []
        for d in days:
            fu = FollowUp(
                followup_id=f"fu_{client.client_id[-6:]}_pl{d}",
                client_id=client.client_id, kind="placement_checkin",
                due_at=(now + timedelta(days=int(d))).isoformat(timespec="seconds"),
                days_marker=int(d), job_id=payload.get("job_id", ""), status="pending",
                dedupe_key=f"placement_checkin:{client.client_id}:{payload.get('job_id','')}:{d}",
                created_at=now_iso())
            self.ctx.crm.save_followup(fu)
            created.append(fu.followup_id)
        self.ctx.audit.record("followup.chain_scheduled", entity="client",
                              entity_id=client.client_id,
                              detail={"kind": "placement", "days": days, "run_id": run_id})
        return {"scheduled": created, "result_ref": client.client_id}

    # -------------------------------------------------------------- helpers
    def _employer_email(self, match: Match | None) -> str:
        from app.core.models import normalize_text
        if match:
            name = normalize_text(match.employer_name)
            for emp in self.ctx.crm.list_employers():
                if normalize_text(emp.name) == name and emp.contact_email:
                    return emp.contact_email
            for known, email in (self.ctx.cfg.get("employers.directory", {}) or {}).items():
                if normalize_text(known) == name:
                    return str(email)
        return str(self.ctx.cfg.get("flows.D_outreach.default_employer_email", ""))

    @staticmethod
    def _parse_dt(text: str) -> datetime | None:
        try:
            dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
