"""Audit log + structured application logging.

Every agent action is appended here as an immutable, hash-chained JSONL record:
  what happened, when, to which record, in which flow run, by which actor.
The `prev_hash`/`hash` chain makes tampering detectable (verify_chain()).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.config import REPO_ROOT

_LOCAL = threading.local()
_WRITE_LOCK = threading.Lock()

SENSITIVE_KEYS = {
    "phone", "email", "date_of_birth", "address_line", "barriers_detail",
    "work_history", "raw_answers", "access_token", "api_key", "refresh_token",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def redact(obj: Any) -> Any:
    """Deep-redact PII before it hits the audit trail."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k.lower() in SENSITIVE_KEYS:
                out[k] = "«redacted»"
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


class AuditLog:
    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        p = Path(path) if path else REPO_ROOT / "runtime" / "audit.jsonl"
        if not p.is_absolute():
            p = REPO_ROOT / p
        p.parent.mkdir(parents=True, exist_ok=True)
        self.path = p

    # -- context (set by the orchestrator per flow run) -----------------------
    @staticmethod
    def set_context(**ctx: Any) -> None:
        store = getattr(_LOCAL, "ctx", {})
        store.update({k: v for k, v in ctx.items() if v is not None})
        _LOCAL.ctx = store

    @staticmethod
    def clear_context() -> None:
        _LOCAL.ctx = {}

    @staticmethod
    def context() -> dict[str, Any]:
        return dict(getattr(_LOCAL, "ctx", {}))

    def _last_hash(self) -> str:
        if not self.path.exists() or self.path.stat().st_size == 0:
            return "genesis"
        with self.path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 65536))
            tail = fh.read().decode("utf-8", "ignore").strip().splitlines()
        if not tail:
            return "genesis"
        try:
            return json.loads(tail[-1])["hash"]
        except Exception:  # pragma: no cover - corrupted tail
            return "corrupt"

    def record(
        self,
        action: str,
        *,
        entity: str | None = None,
        entity_id: str | None = None,
        status: str = "ok",
        actor: str = "agent",
        detail: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        ctx = self.context()
        entry: dict[str, Any] = {
            "ts": iso(),
            "action": action,
            "entity": entity,
            "entity_id": entity_id,
            "status": status,
            "actor": actor,
            "run_id": ctx.get("run_id"),
            "flow": ctx.get("flow"),
            "trigger": ctx.get("trigger"),
            "idempotency_key": idempotency_key,
            "detail": redact(detail or {}),
        }
        try:
            json.dumps(entry, default=str)
        except Exception:  # pragma: no cover - last-resort safety net
            # Never let telemetry break a flow: fall back to a redacted repr.
            entry["detail"] = {"unserialisable_detail": repr(entry.get("detail"))[:2000]}
        with _WRITE_LOCK:
            entry["prev_hash"] = self._last_hash()
            body = json.dumps(entry, sort_keys=True, default=str).encode("utf-8")
            entry["hash"] = hashlib.sha256(body).hexdigest()[:32]
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        logging.getLogger("jpa.audit").info(
            "%s %s/%s %s", action, entity, entity_id, status
        )
        return entry

    # -- convenience ---------------------------------------------------------
    def action(self, key: str, **kw: Any) -> dict[str, Any]:
        return self.record(key, **kw)

    def error(self, key: str, error: BaseException | str, **kw: Any) -> dict[str, Any]:
        return self.record(
            key, status="error", detail={**kw.pop("detail", {}), "error": str(error)}, **kw
        )

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text("utf-8").splitlines() if line.strip()]

    def verify_chain(self) -> tuple[bool, int]:
        prev = "genesis"
        entries = self.entries()
        for i, e in enumerate(entries):
            if e.get("prev_hash") != prev:
                return False, i
            body = {k: v for k, v in e.items() if k != "hash"}
            expect = hashlib.sha256(
                json.dumps(body, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:32]
            if e.get("hash") != expect:
                return False, i
            prev = e["hash"]
        return True, len(entries)


def configure_logging(level: str | None = None) -> None:
    lvl = getattr(logging, (level or os.environ.get("LOG_LEVEL", "INFO")).upper(), logging.INFO)
    if not logging.getLogger().handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)-22s %(message)s")
        )
        logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(lvl)
    logging.getLogger("httpx").setLevel(logging.WARNING)


_audit: AuditLog | None = None


def audit(path: str | None = None) -> AuditLog:
    global _audit
    if _audit is None or path:
        _audit = AuditLog(path)
    return _audit
