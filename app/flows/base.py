"""Flow runtime: the envelope every flow runs inside.

Responsibilities (spec §6):
  * idempotency  — a deterministic key per (flow, subject, event) so replays and
    webhook retries are no-ops rather than duplicate records;
  * isolation    — a flow that raises never corrupts another flow's state; the
    error is caught here, audited, parked in the dead-letter queue and the
    specialist is notified. Nothing is dropped silently;
  * audit        — every step is recorded with run_id + flow + trigger context;
  * observability— `flow_runs` rows carry counters and duration for the dashboard.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
import json
from typing import Any, Callable

from app.core.audit import AuditLog
from app.core.context import AppContext
from app.core.errors import (
    Blocked, DuplicateRecord, FlowError, PermanentError, RetryableError, RetryPolicy, call,
)

log = logging.getLogger("jpa.flow")


@dataclass
class FlowResult:
    flow: str
    run_id: str
    status: str                       # ok | skipped | duplicate | failed
    counters: dict[str, Any] = field(default_factory=dict)
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    duration_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "flow": self.flow, "run_id": self.run_id, "status": self.status,
            "counters": self.counters, "detail": self.detail, "error": self.error,
            "duration_ms": self.duration_ms,
        }


class FlowRuntime:
    """Executes a flow body inside the idempotency + audit + error envelope."""

    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.audit: AuditLog = ctx.audit
        self.state = ctx.state

    # ------------------------------------------------------------------ entry
    def run(self, flow: str, trigger: str, idem_key: str | None,
            body: Callable[[str], dict[str, Any]], *,
            subject_ref: str | None = None, payload: dict[str, Any] | None = None,
            retry_on_failure: bool = True) -> FlowResult:
        started = time.time()
        run_id = self.state.start_run(flow, trigger)
        AuditLog.set_context(run_id=run_id, flow=flow, trigger=trigger)
        self.audit.record("flow.start", entity="flow", entity_id=flow,
                          detail={"trigger": trigger, "subject_ref": subject_ref,
                                  "idem_key": idem_key})

        # ---- idempotency gate ------------------------------------------
        if idem_key:
            ttl = int(self.ctx.cfg.get("runtime.idempotency_ttl_seconds", 900))
            if not self.state.claim(idem_key, flow, run_id, ttl):
                row = self.state.idem_row(idem_key) or {}
                self.audit.record("flow.duplicate_skipped", entity="flow", entity_id=flow,
                                  idempotency_key=idem_key,
                                  detail={"existing_run": row.get("run_id"),
                                          "existing_status": row.get("status")})
                self.state.finish_run(run_id, "duplicate", {"skipped": 1})
                AuditLog.clear_context()
                return FlowResult(flow, run_id, "duplicate",
                                  counters={"skipped_duplicate": 1},
                                  detail={"existing_run": row.get("run_id")},
                                  duration_ms=int((time.time() - started) * 1000))

        # ---- execute ----------------------------------------------------
        try:
            counters = body(run_id) or {}
            if idem_key:
                self.state.complete(idem_key, counters.get("result_ref"))
            self.state.finish_run(run_id, "ok", safe_json(counters))
            self.audit.record("flow.complete", entity="flow", entity_id=flow,
                              detail={"counters": safe_json(counters)},
                              idempotency_key=idem_key)
            return FlowResult(flow, run_id, "ok", counters=safe_json(counters),
                              duration_ms=int((time.time() - started) * 1000))

        except Blocked as exc:
            # gate refused: release the key so the action can run after the gate opens
            if idem_key:
                self.state.release(idem_key, f"blocked: {exc.reason}")
            self.state.finish_run(run_id, "blocked", {"blocked": exc.reason})
            self.audit.record("flow.blocked", entity="flow", entity_id=flow,
                              status="blocked",
                              detail={"reason": exc.reason, **(exc.context or {})},
                              idempotency_key=idem_key)
            AuditLog.clear_context()
            return FlowResult(flow, run_id, "blocked",
                              counters={"blocked": exc.reason},
                              detail={"reason": exc.reason, **(exc.context or {})},
                              error=exc.reason,
                              duration_ms=int((time.time() - started) * 1000))

        except DuplicateRecord as exc:
            if idem_key:
                self.state.complete(idem_key, exc.existing_ref)
            self.state.finish_run(run_id, "duplicate", {"duplicate": 1})
            self.audit.record("flow.duplicate", entity="flow", entity_id=flow,
                              detail={"existing": exc.existing_ref}, idempotency_key=idem_key)
            return FlowResult(flow, run_id, "duplicate",
                              counters={"duplicate": 1},
                              detail={"existing_ref": exc.existing_ref},
                              duration_ms=int((time.time() - started) * 1000))

        except Exception as exc:  # noqa: BLE001 - the envelope's whole point
            error_text = f"{type(exc).__name__}: {exc}"
            if idem_key:
                self.state.fail(idem_key, error_text,
                                released=isinstance(exc, PermanentError))
            self.state.finish_run(run_id, "failed", {}, error_text)
            self.audit.error(f"flow.error.{flow}", exc, entity="flow", entity_id=flow,
                            detail={"subject_ref": subject_ref, "payload_keys":
                                    sorted((payload or {}).keys())})
            dl_id = None
            # Permanent errors (bad input, missing consent) are not retried: the
            # payload is still preserved on the failed run + the specialist task.
            if retry_on_failure and not isinstance(exc, (PermanentError,)):
                dl_id = self.state.dead_letter(
                    flow, payload or {}, error_text, subject_ref=subject_ref,
                    idem_key=idem_key,
                    base_delay_ms=int(self.ctx.cfg.get("runtime.retry.base_delay_ms", 400)),
                    backoff_factor=float(self.ctx.cfg.get("runtime.retry.backoff_factor", 2.0)),
                )
            self._notify_failure(flow, trigger, subject_ref or "unknown", error_text, run_id)
            AuditLog.clear_context()
            return FlowResult(flow, run_id, "failed", detail={"dead_letter_id": dl_id},
                              error=error_text,
                              duration_ms=int((time.time() - started) * 1000))

        finally:
            AuditLog.clear_context()

    # ------------------------------------------------------------- utilities
    def step(self, name: str, fn: Callable[[], Any], *, entity: str | None = None,
             entity_id: str | None = None) -> Any:
        """Run one idempotent step, auditing entry/exit."""
        started = time.time()
        self.audit.record(f"step.{name}.start", entity=entity, entity_id=entity_id)
        try:
            result = fn()
        except FlowError as exc:
            self.audit.record(f"step.{name}.error", entity=entity, entity_id=entity_id,
                              status="error", detail={"error": str(exc)})
            raise
        duration = int((time.time() - started) * 1000)
        self.audit.record(f"step.{name}.ok", entity=entity, entity_id=entity_id,
                          detail={"duration_ms": duration})
        return result

    def with_retry(self, operation: str, fn: Callable[[], Any], *,
                   entity: str | None = None, entity_id: str | None = None,
                   policy: RetryPolicy | None = None) -> Any:
        """Wrap an external call in bounded exponential backoff with audit trail."""
        attempts: list[int] = []

        def on_attempt(attempt: int, exc: BaseException) -> None:
            attempts.append(attempt)
            self.audit.record(f"retry.{operation}", entity=entity, entity_id=entity_id,
                              status="retry" if attempt < (policy or self.ctx.retry).attempts else "exhausted",
                              detail={"attempt": attempt, "error": str(exc)[:300]})

        result = call(operation, fn, policy=policy or self.ctx.retry, on_attempt=on_attempt)
        if attempts:
            self.audit.record(f"retry.{operation}.recovered", entity=entity,
                              entity_id=entity_id,
                              detail={"attempts": len(attempts) + 1})
        return result

    def _notify_failure(self, flow: str, trigger: str, subject_ref: str,
                        error: str, run_id: str) -> None:
        """Never fail silently: email the specialist + open a task."""
        try:
            self.state.add_task(
                kind="flow_error",
                title=f"Flow {flow} failed — {subject_ref}",
                detail=error[:2000],
                subject_ref=subject_ref,
                priority="high",
                dedupe_key=f"flow_error:{flow}:{subject_ref}:{run_id}",
            )
        except Exception:  # pragma: no cover
            log.exception("could not open error task")
        try:
            outgoing = self.ctx.composer.specialist_error(
                flow=flow, trigger=trigger, subject_ref=subject_ref,
                attempts=int(self.ctx.cfg.get("runtime.retry.attempts", 4)),
                error=error, run_id=run_id)
            self.ctx.mail.send(to=outgoing.to, subject=outgoing.subject, body=outgoing.body,
                               draft=True, message_key=outgoing.message_key)
            self.audit.record("notify.specialist.failure", entity="flow", entity_id=flow,
                              detail={"to": outgoing.to, "run_id": run_id})
        except Exception:  # pragma: no cover
            log.exception("could not notify specialist of failure")


def safe_json(value: Any, depth: int = 0) -> Any:
    """Make arbitrary flow output JSON-safe for logs, HTTP and the DLQ."""
    if depth > 6:
        return "…"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): safe_json(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [safe_json(v, depth + 1) for v in value]
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            return safe_json(to_dict(), depth + 1)
        except Exception:  # pragma: no cover
            return repr(value)[:400]
    if hasattr(value, "__dict__"):
        return safe_json({k: v for k, v in vars(value).items() if not k.startswith("_")},
                         depth + 1)
    return str(value)[:400]


def flow_enabled(ctx: AppContext, flow_key: str) -> bool:
    return bool(ctx.cfg.get(f"flows.{flow_key}.enabled", False))
