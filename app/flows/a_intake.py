"""Flow A — New Client Intake.

Trigger: a new Google Form submission (webhook/n8n, or `agent intake --form ...`).

Steps (each independently audited; failure of a downstream step does not erase
the client record the upstream steps committed):

  1. normalize the raw form payload against the FormSpec
  2. validate required fields + formats  -> reject with a task, never a crash
  3. find-or-create the CRM contact keyed on a stable dedupe key (email > phone
     > name) — this is what makes re-submissions idempotent
  4. attach consent evidence (version + timestamp) or flag it as missing
  5. hand off to Flow B (CV generation) and Flow C (job search) as *separate*
     flow runs, so a matching outage cannot block a CV
  6. project the CRM to Sheets (Clients/Pipeline tabs)
  7. send the welcome email
  8. open a specialist review task

The flow returns counters plus the client reference; `run_id` is threaded into
the downstream flows' idempotency keys so a replayed intake cannot re-generate a
second CV or a second shortlist.

Envelope (idempotency, retries, DLQ, failure notification) lives in FlowRuntime.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from app.connectors.forms import validate_intake
from app.core.context import AppContext
from app.core.models import (
    Client, build_client_code, build_dedupe_key, normalize_email, normalize_phone, stable_hash,
)
from app.flows.base import FlowResult, FlowRuntime, flow_enabled
from app.flows.sheets_sync import SheetsProjector

log = logging.getLogger("jpa.flow.a")

FLOW = "A_intake"


class IntakeFlow:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.rt = FlowRuntime(ctx)

    # ------------------------------------------------------------------ entry
    def run(self, form_payload: dict[str, Any], *,
            downstream: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
            idem_key: str | None = None) -> FlowResult:
        """`downstream(flow_name, payload)` is injected by the orchestrator to
        call Flows B and C without importing them here (keeps flows independent)."""
        answers = self.ctx.forms.normalize_submission(form_payload)
        key = idem_key or self.idempotency_key(answers, form_payload)

        def body(run_id: str) -> dict[str, Any]:
            return self._execute(run_id, answers, form_payload, downstream)

        return self.rt.run(FLOW, "google_form_response", key, body,
                           payload={"answers": answers, "idem_key": key},
                           retry_on_failure=flow_enabled(self.ctx, FLOW))

    # ------------------------------------------------------------------ keys
    @staticmethod
    def idempotency_key(answers: dict[str, Any], raw: dict[str, Any]) -> str:
        identity = build_dedupe_key(answers.get("email"), answers.get("phone"),
                                    str(answers.get("full_name", "")))
        response_id = str(answers.get("_response_id") or "").strip()
        if response_id:
            return f"A_intake:response:{response_id}"
        content = stable_hash(
            answers.get("full_name"), answers.get("email"), answers.get("skills"),
            answers.get("work_history"), answers.get("availability"), length=20)
        return f"A_intake:{identity}:{content}"

    # -------------------------------------------------------------- execution
    def _execute(self, run_id: str, answers: dict[str, Any], raw: dict[str, Any],
                 downstream: Callable[[str, dict[str, Any]], dict[str, Any]] | None
                 ) -> dict[str, Any]:
        counters: dict[str, Any] = {"steps": []}

        # -- 2. validate ---------------------------------------------------
        ok, errors, warnings = validate_intake(answers)
        self.ctx.audit.record("intake.validate", entity="form_submission",
                              entity_id=str(answers.get("_response_id", "")),
                              status="ok" if ok else "invalid",
                              detail={"errors": errors, "warnings": warnings})
        counters["warnings"] = warnings
        if not ok:
            task_id = self.ctx.state.add_task(
                kind="intake_rejected",
                title=f"Intake rejected — {answers.get('full_name') or 'unknown'}",
                detail="; ".join(errors),
                subject_ref=str(answers.get("_response_id", "")),
                priority="high",
                payload={"errors": errors, "answers": answers},
                dedupe_key=f"intake_rejected:{stable_hash(*errors, length=10)}",
            )
            self.ctx.crm.add_task({
                "kind": "intake_rejected",
                "title": f"Intake rejected — {answers.get('full_name') or 'unknown'}",
                "detail": "; ".join(errors), "priority": "high", "status": "open",
            })
            counters.update({"rejected": True, "errors": errors, "task_id": task_id})
            # Reject = stop the pipeline, but the submission is preserved for the human.
            return counters

        # -- 3. find-or-create CRM contact ---------------------------------
        dedupe_key = build_dedupe_key(answers.get("email"), answers.get("phone"),
                                      str(answers.get("full_name", "")))
        existing = self.ctx.crm.find_client_by_key(dedupe_key)
        created = existing is None

        if existing:
            client = self._merge(existing, answers)
            self.ctx.audit.record("crm.client.merge", entity="client",
                                  entity_id=client.client_id,
                                  detail={"dedupe_key": dedupe_key,
                                          "response_id": answers.get("_response_id")})
        else:
            seq = self.ctx.crm.next_client_sequence()
            client_id = f"cl_{stable_hash(dedupe_key, length=12)}"
            client = Client.from_form(
                answers, client_id=client_id,
                client_code=build_client_code(str(answers.get("full_name", "")), seq=seq),
            )
            client.dedupe_key = dedupe_key
            self.ctx.audit.record("crm.client.create", entity="client",
                                  entity_id=client_id,
                                  detail={"dedupe_key": dedupe_key,
                                          "email": normalize_email(client.email),
                                          "phone_normalized": normalize_phone(client.phone)})
        client.dedupe_key = dedupe_key
        client = self.ctx.crm.upsert_client(client)   # CRM FIRST — always
        counters.update({"client_id": client.client_id, "client_code": client.client_code,
                         "created": created})
        counters["steps"].append("crm_upsert")

        # -- 4. consent evidence -------------------------------------------
        if not client.consent_share_cv:
            self.ctx.state.add_task(
                kind="consent_missing",
                title=f"Consent not given — {client.full_name}",
                detail="CV cannot be shared with employers until consent is on file.",
                subject_ref=client.client_id, priority="high",
                dedupe_key=f"consent_missing:{client.client_id}",
            )
            counters["consent_missing"] = True
        self.ctx.crm.log_event({
            "entity": "client", "entity_id": client.client_id, "action": "intake_received",
            "run_id": run_id,
            "payload": {"consent": client.consent_share_cv,
                        "consent_version": client.consent_text_version,
                        "warnings": warnings},
        })

        # -- 5. downstream flows (independent runs) ------------------------
        if downstream:
            for flow_name, payload in (
                ("B_cv", {"client_id": client.client_id, "reason": "intake",
                          "intake_run_id": run_id}),
                ("C_matching", {"client_id": client.client_id, "reason": "new_client",
                                "intake_run_id": run_id}),
            ):
                try:
                    result = downstream(flow_name, payload)
                    counters["steps"].append(f"downstream:{flow_name}:{result.get('status')}")
                    counters[f"{flow_name}_status"] = result.get("status")
                except Exception as exc:  # noqa: BLE001 - isolation is the point
                    log.warning("downstream %s failed: %s", flow_name, exc)
                    self.ctx.audit.record("intake.downstream_failure", entity="flow",
                                          entity_id=flow_name, status="error",
                                          detail={"error": str(exc)})
                    counters.setdefault("downstream_failures", []).append(
                        {"flow": flow_name, "error": str(exc)})

        # -- 6. Sheets projection ------------------------------------------
        projector = SheetsProjector(self.ctx)
        sheet_result = projector.project(["Clients", "Pipeline"])
        counters["sheets"] = {k: v.get("row_count") for k, v in sheet_result.items()}
        counters["steps"].append("sheets_sync")

        # -- 7. welcome email ----------------------------------------------
        if self.ctx.cfg.get("flows.A_intake.send_welcome_email", True) and client.email:
            outgoing = self.ctx.composer.welcome_client(client)
            sent = self.rt.with_retry(
                "gmail.send.welcome",
                lambda: self.ctx.mail.send(
                    to=outgoing.to, subject=outgoing.subject, body=outgoing.body,
                    draft=False, message_key=outgoing.message_key),
                entity="client", entity_id=client.client_id)
            counters["welcome_email"] = sent.get("status")
            self.ctx.crm.log_event({
                "entity": "client", "entity_id": client.client_id,
                "action": "welcome_email_sent", "run_id": run_id,
                "payload": {"message_id": sent.get("id"), "status": sent.get("status")},
            })
            counters["steps"].append("welcome_email")

        # -- 8. specialist task --------------------------------------------
        if self.ctx.cfg.get("flows.A_intake.create_specialist_task", True):
            title = (f"Review new client {client.full_name} ({client.client_code})"
                     if created else f"Re-review updated client {client.full_name}")
            task_id = self.ctx.state.add_task(
                kind="review_new_client", title=title,
                detail=(f"Skills: {', '.join(client.skills) or 'none given'} | "
                        f"Availability: {client.availability or 'unknown'} | "
                        f"Consent: {'yes' if client.consent_share_cv else 'NO'}"),
                subject_ref=client.client_id, priority="high" if not client.consent_share_cv else "normal",
                assignee=self.ctx.specialist_email,
                dedupe_key=f"review_client:{client.client_id}",
            )
            self.ctx.crm.add_task({
                "task_id": task_id, "kind": "review_new_client", "title": title,
                "detail": f"Client {client.client_code}", "subject_ref": client.client_id,
                "priority": "normal", "status": "open",
            })
            counters["task_id"] = task_id
            counters["steps"].append("specialist_task")

        counters["result_ref"] = client.client_id
        return counters

    # ------------------------------------------------------------------ merge
    def _merge(self, existing: Client, answers: dict[str, Any]) -> Client:
        """Merge a re-submission into the master record without losing data.

        Rules: non-empty incoming wins; consent is sticky-once-true (withdrawing
        consent needs an explicit human action, not a form glitch); work history
        is replaced only if the incoming answer is non-empty; the pipeline stage
        never regresses to `new_intake`.
        """
        incoming = Client.from_form(
            answers, client_id=existing.client_id, client_code=existing.client_code)
        data = existing.to_dict()
        for field_name in (
            "full_name", "email", "phone", "location", "postcode", "skills",
            "certifications", "availability", "schedule_constraints", "transport",
            "languages", "barriers", "accommodations", "preferred_job_types",
            "salary_expectation", "max_commute_minutes",
        ):
            value = getattr(incoming, field_name)
            if value not in (None, "", [], 0):
                data[field_name] = incoming.work_history if field_name == "work_history" else value
        if incoming.work_history:
            data["work_history"] = [w.__dict__ for w in incoming.work_history]
        if incoming.consent_share_cv and not existing.consent_share_cv:
            data["consent_share_cv"] = True
            data["consent_at"] = incoming.consent_at
            data["consent_text_version"] = incoming.consent_text_version
        if existing.pipeline_stage == "new_intake":
            data["pipeline_stage"] = existing.pipeline_stage
        return Client.from_dict(data)
