"""Flow B — CV Generation.

Trigger: client.created (via Flow A) or client.updated when a CV-relevant field
changes (`Client.cv_fingerprint` covers exactly the CV-relevant subset).

Steps:
  1. load the master client from the CRM
  2. fingerprint check -> if the stored CV already matches, skip (idempotent)
  3. render HTML from the template, then PDF
  4. store the artefact and attach it to the CRM record (cv_document_id/version)
  5. email the PDF to the client
  6. log a `cv_generated` event on the client

Consent is NOT required to email the client their own CV — it is required for
*sending it to an employer* (Flow D enforces that gate).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from app.core.context import AppContext
from app.core.errors import NotFound, PermanentError
from app.cv.renderer import generate_cv
from app.flows.base import FlowResult, FlowRuntime, flow_enabled

log = logging.getLogger("jpa.flow.b")
FLOW = "B_cv"


class CVFlow:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.rt = FlowRuntime(ctx)

    def run(self, payload: dict[str, Any], *, force: bool = False) -> FlowResult:
        client_id = payload.get("client_id")
        if not client_id:
            return FlowResult(FLOW, "", "failed", error="payload missing client_id")

        def body(run_id: str) -> dict[str, Any]:
            return self._execute(run_id, client_id, payload, force=force)

        # Idempotency is fingerprint-based: same client + same CV-relevant data
        # => the same key => the run is a no-op even before we look at the file.
        client = self.ctx.crm.get_client(client_id)
        fingerprint = client.cv_fingerprint if client else "unknown"
        key = f"B_cv:{client_id}:{fingerprint}" if not force else None
        return self.rt.run(FLOW, payload.get("reason", "client.created"), key, body,
                           subject_ref=client_id, payload=payload,
                           retry_on_failure=flow_enabled(self.ctx, FLOW))

    def _execute(self, run_id: str, client_id: str, payload: dict[str, Any],
                 *, force: bool) -> dict[str, Any]:
        counters: dict[str, Any] = {"steps": []}

        client = self.ctx.crm.get_client(client_id)
        if not client:
            raise NotFound(f"client {client_id} not in CRM")

        # -- 2. already generated for this fingerprint? --------------------
        if (not force and client.cv_document_id
                and client.cv_document_id == f"cv_{client.cv_fingerprint}"):
            self.ctx.audit.record("cv.skip_unchanged", entity="client", entity_id=client_id,
                                  detail={"document_id": client.cv_document_id})
            counters.update({"skipped": True, "document_id": client.cv_document_id,
                             "result_ref": client.cv_document_id})
            return counters

        # -- 3. render -----------------------------------------------------
        out_dir = self.ctx.path("cv")
        issuer = str(self.ctx.cfg.get("flows.B_cv.issuer", "Job Placement Assistant"))
        backend = str(self.ctx.cfg.get("flows.B_cv.pdf_backend", "auto"))
        max_words = int(self.ctx.cfg.get("flows.B_cv.max_bullet_words", 28))

        doc = self.rt.with_retry(
            "cv.render",
            lambda: generate_cv(client, out_dir=out_dir, issuer=issuer,
                                backend=backend, force=force,
                                max_bullet_words=max_words),
            entity="client", entity_id=client_id)
        counters["steps"].append("render")

        if doc.get("skipped") and not force:
            counters.update({"skipped": True, "document_id": doc["document_id"]})
            return counters

        # -- 4. attach to CRM (master) -------------------------------------
        stored = self.ctx.crm.attach_document(client_id, {
            "document_id": doc["document_id"], "kind": "cv", "filename": doc["filename"],
            "path": doc["path"], "sha256": doc["sha256"], "bytes": doc["bytes"],
            "meta": {"template_version": doc["template_version"],
                     "backend": doc["backend"], "fingerprint": doc["fingerprint"],
                     "run_id": run_id},
        })
        updated = self.ctx.crm.update_client(client_id, {
            "cv_document_id": doc["document_id"],
            "cv_generated_at": stored.get("created_at") or "",
            "cv_version": (client.cv_version or 0) + 1,
            "pipeline_stage": ("cv_ready" if client.pipeline_stage in {"new_intake", ""}
                               else client.pipeline_stage),
        })
        counters.update({"document_id": doc["document_id"], "fingerprint": doc["fingerprint"],
                         "pdf_path": doc["path"], "pdf_bytes": doc["bytes"],
                         "cv_version": updated.cv_version})
        counters["steps"].append("crm_attach")
        self.ctx.audit.record("cv.generated", entity="client", entity_id=client_id,
                              detail={"document_id": doc["document_id"],
                                      "sha256": doc["sha256"],
                                      "template_version": doc["template_version"],
                                      "backend": doc["backend"]})

        # -- 5. email to client --------------------------------------------
        if client.email:
            outgoing = self.ctx.composer.cv_ready_client(client, pdf_path=doc["path"])
            sent = self.rt.with_retry(
                "gmail.send.cv",
                lambda: self.ctx.mail.send(
                    to=outgoing.to, subject=outgoing.subject, body=outgoing.body,
                    attachments=outgoing.attachments, draft=False,
                    message_key=outgoing.message_key),
                entity="client", entity_id=client_id)
            counters["cv_email"] = sent.get("status")
            counters["steps"].append("email_client")
        else:
            counters["cv_email"] = "skipped_no_email"
            self.ctx.state.add_task(
                kind="missing_email",
                title=f"No email on file for {client.full_name}",
                detail="CV generated but could not be emailed.",
                subject_ref=client_id, dedupe_key=f"missing_email:{client_id}")

        # -- 6. event log ---------------------------------------------------
        self.ctx.crm.log_event({
            "entity": "client", "entity_id": client_id, "action": "cv_generated",
            "run_id": run_id,
            "payload": {"document_id": doc["document_id"], "sha256": doc["sha256"],
                        "cv_version": updated.cv_version,
                        "template_version": doc["template_version"]},
        })
        counters["result_ref"] = doc["document_id"]
        return counters
