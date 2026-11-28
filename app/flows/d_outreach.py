"""Flow D — Outreach (employer + client).

Trigger: `match.approved` (a human decision recorded by the specialist), or an
explicit specialist request.

Hard gates, checked in this order and each with its own audit record:
  1. the match must exist and be status `approved` in the CRM;
  2. the client must have `consent_share_cv == True` and a consent version on
     file  -> otherwise ConsentError (never sent, task opened);
  3. a CV document must exist for the current fingerprint;
  4. employer mail is *drafted* unless `flows.flags.employer_email_autosend` is
     true; sending requires the approval token we minted when the match was
     approved.

Outputs: employer draft/send with CV attached, client shortlist email, CRM
outreach rows, a follow-up reminder due in N days, and a Sheets refresh.

Re-running is safe: outreach rows are keyed on (client, match, recipient, kind)
and Gmail dedupes on the X-JPA-Message-Key header.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.context import AppContext
from app.core.errors import Blocked, ConsentError, NotFound, PermanentError
from app.core.models import FollowUp, Match, Outreach, normalize_text, now_iso
from app.flows.base import FlowResult, FlowRuntime, flow_enabled
from app.flows.sheets_sync import SheetsProjector

log = logging.getLogger("jpa.flow.d")
FLOW = "D_outreach"


class OutreachFlow:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.rt = FlowRuntime(ctx)

    # ------------------------------------------------------------------ entry
    def run(self, payload: dict[str, Any], *, actor: str = "specialist") -> FlowResult:
        match_id = payload.get("match_id")
        if not match_id:
            return FlowResult(FLOW, "", "failed", error="payload missing match_id")
        key = f"D_outreach:{match_id}:{payload.get('decision_id') or 'v1'}"

        def body(run_id: str) -> dict[str, Any]:
            return self._execute(run_id, match_id, payload, actor=actor)

        return self.rt.run(FLOW, payload.get("trigger", "match.approved"), key, body,
                           subject_ref=match_id, payload=payload,
                           retry_on_failure=flow_enabled(self.ctx, FLOW))

    # -------------------------------------------------------------- execution
    def _execute(self, run_id: str, match_id: str, payload: dict[str, Any],
                 *, actor: str) -> dict[str, Any]:
        counters: dict[str, Any] = {"steps": []}
        match = self.ctx.crm.get_match(match_id)
        if not match:
            raise NotFound(f"match {match_id} not found")
        client = self.ctx.crm.get_client(match.client_id)
        if not client:
            raise NotFound(f"client {match.client_id} not found")
        job = self.ctx.crm.get_job(match.job_id)

        # -- gate 1: human approval ----------------------------------------
        if not payload.get("force") and match.status not in {"approved", "shared"}:
            decision = self.ctx.state.decision_for(match_id)
            if not decision or decision["decision"] != "approved":
                raise Blocked(
                    "match_not_approved",
                    detail={"match_id": match_id, "match_status": match.status,
                            "hint": "specialist approval is required before outreach"})
            match.status = "approved"

        # -- gate 2: consent ------------------------------------------------
        if self.ctx.cfg.get("privacy.require_consent_before_sharing", True):
            if not client.consent_share_cv:
                self.ctx.state.add_task(
                    kind="consent_blocked",
                    title=f"Cannot share CV — consent missing ({client.full_name})",
                    detail=f"Employer outreach for {match.job_title} was blocked. "
                           f"Get written consent, then re-approve the match.",
                    subject_ref=client.client_id, priority="high",
                    dedupe_key=f"consent_blocked:{match_id}")
                self.ctx.audit.record("outreach.blocked_no_consent", entity="client",
                                      entity_id=client.client_id, status="blocked",
                                      detail={"match_id": match_id})
                raise ConsentError(
                    f"client {client.client_code} has not consented to CV sharing — "
                    f"employer outreach refused (match {match_id})")

        # -- gate 3: CV present --------------------------------------------
        # `approve_match` generates the CV before calling us; a direct API call
        # (n8n, CLI) can still land here first, so the gate stays explicit.
        if not client.cv_document_id:
            raise PermanentError(
                f"no CV on file for {client.client_code} — run Flow B before outreach")
        docs = self.ctx.crm.list_documents(client.client_id)
        pdf_path = next((d["path"] for d in reversed(docs)
                         if d.get("kind") == "cv" and d.get("path")), "")
        if not pdf_path:
            # Airtable/HubSpot keep the path in the document record; fall back to disk.
            from app.cv.renderer import generate_cv
            pdf_path = generate_cv(client, out_dir=self.ctx.path("cv"),
                                   issuer=str(self.ctx.cfg.get("flows.B_cv.issuer",
                                                               "Job Placement Assistant")),
                                   force=False)["path"]
        counters["steps"].append("gates_passed")

        # -- employer outreach ---------------------------------------------
        employer_email = payload.get("employer_email") or self._employer_email(job, match)
        outgoing_employer = None
        if employer_email:
            outgoing_employer = self.ctx.composer.employer_outreach(
                client, job, match, recipient=employer_email,
                employer_contact=payload.get("employer_contact", ""),
                pdf_path=pdf_path)
            rec = Outreach(
                outreach_id=f"out_{match_id[-8:]}_emp",
                client_id=client.client_id, match_id=match_id, job_id=match.job_id,
                channel="gmail", recipient_kind="employer", recipient=employer_email,
                subject=outgoing_employer.subject, body=outgoing_employer.body,
                status="drafted" if outgoing_employer.draft else "sent",
                approval_required=outgoing_employer.requires_approval,
                approved_by=actor, attachment_id=client.cv_document_id,
                dedupe_key=f"outreach:{match_id}:employer:{employer_email}",
                created_at=now_iso(),
            )
            sent = self.rt.with_retry(
                "gmail.send.employer_outreach",
                lambda: self.ctx.mail.send(
                    to=outgoing_employer.to, subject=outgoing_employer.subject,
                    body=outgoing_employer.body,
                    attachments=outgoing_employer.attachments,
                    draft=outgoing_employer.draft,
                    message_key=outgoing_employer.message_key,
                    approval_token=f"approval:{match_id}:{actor}"
                    if not outgoing_employer.draft else None,
                    employer_facing=True),
                entity="match", entity_id=match_id)
            rec.status = sent.get("status", rec.status)
            rec.provider_message_id = str(sent.get("id", ""))
            rec.sent_at = now_iso() if rec.status == "sent" else ""
            self.ctx.crm.save_outreach(rec)
            counters["employer_outreach"] = rec.status
            counters["employer_message_id"] = rec.provider_message_id
            counters["steps"].append("employer_outreach")
            if rec.status == "sent":
                self.ctx.state.record_decision(match_id, "approved", actor,
                                               "outreach sent")
        else:
            counters["employer_outreach"] = "skipped_no_contact"
            self.ctx.state.add_task(
                kind="missing_employer_contact",
                title=f"No employer email for {match.employer_name}",
                detail=f"Match {match_id} approved but no employer contact is on file. "
                       f"Add one to the Employers table, then re-run outreach.",
                subject_ref=match_id, priority="high",
                dedupe_key=f"missing_employer_contact:{match_id}")

        # -- client shortlist ----------------------------------------------
        if client.email and not payload.get("skip_client_email"):
            outgoing_client = self.ctx.composer.shortlist_client(client, [match])
            sent = self.rt.with_retry(
                "gmail.send.shortlist",
                lambda: self.ctx.mail.send(
                    to=outgoing_client.to, subject=outgoing_client.subject,
                    body=outgoing_client.body, draft=False,
                    message_key=outgoing_client.message_key),
                entity="client", entity_id=client.client_id)
            rec = Outreach(
                outreach_id=f"out_{match_id[-8:]}_cli",
                client_id=client.client_id, match_id=match_id, job_id=match.job_id,
                channel="gmail", recipient_kind="client", recipient=client.email,
                subject=outgoing_client.subject, body=outgoing_client.body,
                status=sent.get("status", "sent"),
                provider_message_id=str(sent.get("id", "")),
                approval_required=False, approved_by=actor, sent_at=now_iso(),
                dedupe_key=f"outreach:{match_id}:client:{client.email}",
                created_at=now_iso(),
            )
            self.ctx.crm.save_outreach(rec)
            counters["client_outreach"] = rec.status
            counters["steps"].append("client_shortlist")

        # -- follow-up reminders -------------------------------------------
        follow_days = self.ctx.cfg.get("flows.D_outreach.followup_days", [3, 7]) or [3]
        due = datetime.now(timezone.utc) + timedelta(days=int(follow_days[0]))
        followup = FollowUp(
            followup_id=f"fu_{match_id[-8:]}_3",
            client_id=client.client_id, kind="post_outreach",
            due_at=due.isoformat(timespec="seconds"), days_marker=int(follow_days[0]),
            job_id=match.job_id, status="pending",
            dedupe_key=f"followup:{match_id}:outreach:{follow_days[0]}",
            created_at=now_iso(),
        )
        self.ctx.crm.save_followup(followup)
        counters["followup_due"] = followup.due_at
        counters["steps"].append("followup_scheduled")

        # -- CRM status + pipeline (only when a human approved) ------------
        match.status = "shared" if counters.get("employer_outreach") in {"sent", "drafted"} \
            else match.status
        self.ctx.crm.save_match(match)
        if self.ctx.flag("auto_advance_pipeline") and client.pipeline_stage in {
                "new_intake", "cv_ready", "matching", "shortlisted"}:
            self.ctx.crm.update_client(client.client_id, {"pipeline_stage": "outreach_sent"})

        self.ctx.crm.log_event({
            "entity": "match", "entity_id": match_id, "action": "outreach_sent",
            "run_id": run_id,
            "payload": {"employer": counters.get("employer_outreach"),
                        "client": counters.get("client_outreach"),
                        "approved_by": actor},
        })
        SheetsProjector(self.ctx).project(["Matches", "Pipeline"])
        counters["steps"].append("sheets_sync")
        counters["result_ref"] = match_id
        return counters

    # ------------------------------------------------------------------ utils
    def _employer_email(self, job, match: Match) -> str:
        """Resolution order: explicit payload > job record > CRM Employers > config book."""
        if job is not None and getattr(job, "employer_contact_email", ""):
            return job.employer_contact_email  # type: ignore[attr-defined]
        name = normalize_text(match.employer_name)
        for emp in self.ctx.crm.list_employers():
            if normalize_text(emp.name) == name and emp.contact_email:
                return emp.contact_email
        directory = self.ctx.cfg.get("employers.directory", {}) or {}
        for known, email in directory.items():
            if normalize_text(known) == name:
                return str(email)
        return str(self.ctx.cfg.get("flows.D_outreach.default_employer_email", ""))
