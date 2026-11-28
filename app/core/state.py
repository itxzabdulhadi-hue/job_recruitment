"""Runtime state: idempotency ledger, locks, dead-letter queue, task queue, run log.

SQLite (stdlib) keeps the demo zero-install while still giving us the durable
guarantees the spec asks for:

* `idempotency`  — a flow run keyed by a deterministic key can only take effect
  once. Re-delivered webhooks / replayed n8n executions become no-ops.
* `locks`        — prevents two concurrent runs of the same key.
* `dead_letter`  — nothing is ever silently dropped: failed payloads land here
  with attempt counts and are retried by the DLQ worker.
* `tasks`        — the specialist's human-in-the-loop queue.
* `flow_runs`    — per-run metrics (attempts, counters, duration) for reporting.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.core.audit import iso, utcnow
from app.core.config import REPO_ROOT

SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency (
    key           TEXT PRIMARY KEY,
    flow          TEXT NOT NULL,
    run_id        TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'in_progress',
    result_ref    TEXT,
    attempts      INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS locks (
    key         TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dead_letter (
    id            TEXT PRIMARY KEY,
    flow          TEXT NOT NULL,
    subject_ref   TEXT,
    idem_key      TEXT,
    payload       TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    next_retry_at REAL NOT NULL,
    created_at    TEXT NOT NULL,
    resolved_at   TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    detail      TEXT,
    subject_ref TEXT,
    priority    TEXT NOT NULL DEFAULT 'normal',
    status      TEXT NOT NULL DEFAULT 'open',
    assignee    TEXT,
    payload     TEXT,
    created_at  TEXT NOT NULL,
    resolved_at TEXT,
    dedupe_key  TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS flow_runs (
    id          TEXT PRIMARY KEY,
    flow        TEXT NOT NULL,
    trigger     TEXT,
    status      TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    counters    TEXT,
    error       TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
    match_id   TEXT PRIMARY KEY,
    decision   TEXT NOT NULL,
    actor      TEXT NOT NULL,
    note       TEXT,
    decided_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dl_retry ON dead_letter(next_retry_at, resolved_at);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, kind);
"""


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class StateStore:
    def __init__(self, path: str | Path | None = None) -> None:
        p = Path(path) if path else REPO_ROOT / "runtime" / "state.sqlite3"
        if not p.is_absolute():
            p = REPO_ROOT / p
        if str(p) != ":memory:":
            p.parent.mkdir(parents=True, exist_ok=True)
        self.path = p
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(p), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ utils
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        self._conn.close()

    # ---------------------------------------------------------- idempotency
    def claim(self, key: str, flow: str, run_id: str, ttl_seconds: int = 900) -> bool:
        """Return True if this run owns the key (first time), False if already done/in-flight."""
        now = utcnow()
        with self.tx() as cx:
            row = cx.execute("SELECT * FROM idempotency WHERE key=?", (key,)).fetchone()
            if row is None:
                cx.execute(
                    "INSERT INTO idempotency(key,flow,run_id,status,attempts,created_at,updated_at)"
                    " VALUES(?,?,?,'in_progress',1,?,?)",
                    (key, flow, run_id, iso(now), iso(now)),
                )
                return True
            if row["status"] == "completed":
                return False
            # A failed / blocked / released run never took effect, so the key is
            # free to claim again (e.g. outreach after the specialist approved).
            if row["status"] in {"failed", "blocked", "released"}:
                cx.execute(
                    "UPDATE idempotency SET status='in_progress', run_id=?, attempts=attempts+1,"
                    " updated_at=? WHERE key=?", (run_id, iso(now), key))
                return True
            # in_progress: only steal if stale (crash recovery)
            age = (now - datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00"))).total_seconds()
            if age > ttl_seconds:
                cx.execute(
                    "UPDATE idempotency SET run_id=?, attempts=attempts+1, updated_at=? WHERE key=?",
                    (run_id, iso(now), key),
                )
                return True
            return False

    def complete(self, key: str, result_ref: str | None = None) -> None:
        with self.tx() as cx:
            cx.execute(
                "UPDATE idempotency SET status='completed', result_ref=?, updated_at=? WHERE key=?",
                (result_ref, iso(), key),
            )

    def fail(self, key: str, error: str, *, released: bool = False) -> None:
        """Mark a run as failed. `released=True` means the action may be retried freely."""
        with self.tx() as cx:
            cx.execute(
                "UPDATE idempotency SET status=?, updated_at=? WHERE key=?",
                ("released" if released else "failed", iso(), key),
            )

    def release(self, key: str, reason: str = "") -> None:
        self.fail(key, reason, released=True)

    def idem_row(self, key: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM idempotency WHERE key=?", (key,)).fetchone()
        return dict(row) if row else None

    # ---------------------------------------------------------------- locks
    def acquire_lock(self, key: str, owner: str, ttl_seconds: int = 300) -> bool:
        now = time.time()
        with self.tx() as cx:
            cx.execute("DELETE FROM locks WHERE expires_at < ?", (now,))
            try:
                cx.execute(
                    "INSERT INTO locks(key,owner,acquired_at,expires_at) VALUES(?,?,?,?)",
                    (key, owner, iso(), now + ttl_seconds),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def release_lock(self, key: str, owner: str) -> None:
        with self.tx() as cx:
            cx.execute("DELETE FROM locks WHERE key=? AND owner=?", (key, owner))

    # ---------------------------------------------------------- flow runs
    def start_run(self, flow: str, trigger: str) -> str:
        run_id = new_id("run")
        with self.tx() as cx:
            cx.execute(
                "INSERT INTO flow_runs(id,flow,trigger,status,started_at) VALUES(?,?,?,'running',?)",
                (run_id, flow, trigger, iso()),
            )
        return run_id

    def finish_run(self, run_id: str, status: str, counters: dict[str, Any] | None = None,
                   error: str | None = None) -> None:
        with self.tx() as cx:
            cx.execute(
                "UPDATE flow_runs SET status=?,finished_at=?,counters=?,error=? WHERE id=?",
                (status, iso(), json.dumps(counters or {}), error, run_id),
            )

    def runs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM flow_runs ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["counters"] = json.loads(d["counters"] or "{}")
            out.append(d)
        return out

    # ---------------------------------------------------------- dead letter
    def dead_letter(
        self, flow: str, payload: dict[str, Any], error: str, *,
        subject_ref: str | None = None, idem_key: str | None = None, attempts: int = 1,
        base_delay_ms: int = 400, backoff_factor: float = 2.0, max_delay_ms: int = 60_000,
    ) -> str:
        dl_id = new_id("dl")
        delay = min(base_delay_ms * (backoff_factor ** (attempts - 1)), max_delay_ms) / 1000
        with self.tx() as cx:
            cx.execute(
                "INSERT INTO dead_letter(id,flow,subject_ref,idem_key,payload,attempts,"
                "last_error,next_retry_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (dl_id, flow, subject_ref, idem_key, json.dumps(payload, default=str),
                 attempts, error, time.time() + delay, iso()),
            )
        return dl_id

    def due_dead_letters(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM dead_letter WHERE resolved_at IS NULL AND next_retry_at <= ?"
            " ORDER BY next_retry_at LIMIT ?", (time.time(), limit),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(d)
        return out

    def bounce_dead_letter(self, dl_id: str, error: str, *, max_attempts: int = 8,
                           base_delay_ms: int = 400, backoff_factor: float = 2.0,
                           max_delay_ms: int = 3_600_000) -> str:
        """Schedule the next retry, or park permanently after max attempts."""
        row = self._conn.execute("SELECT attempts FROM dead_letter WHERE id=?", (dl_id,)).fetchone()
        attempts = (row["attempts"] if row else 1) + 1
        if attempts > max_attempts:
            with self.tx() as cx:
                cx.execute(
                    "UPDATE dead_letter SET attempts=?, last_error=?, resolved_at=? WHERE id=?",
                    (attempts, f"PERMANENT: {error}", iso(), dl_id),
                )
            return "parked"
        delay = min(base_delay_ms * (backoff_factor ** (attempts - 1)), max_delay_ms) / 1000
        with self.tx() as cx:
            cx.execute(
                "UPDATE dead_letter SET attempts=?, last_error=?, next_retry_at=? WHERE id=?",
                (attempts, error, time.time() + delay, dl_id),
            )
        return "retry"

    def resolve_dead_letter(self, dl_id: str) -> None:
        with self.tx() as cx:
            cx.execute("UPDATE dead_letter SET resolved_at=? WHERE id=?", (iso(), dl_id))

    def dead_letters(self, include_resolved: bool = False) -> list[dict[str, Any]]:
        q = "SELECT * FROM dead_letter"
        if not include_resolved:
            q += " WHERE resolved_at IS NULL"
        rows = self._conn.execute(q + " ORDER BY created_at DESC LIMIT 200").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(d)
        return out

    # --------------------------------------------------------------- tasks
    def add_task(self, kind: str, title: str, *, detail: str = "", subject_ref: str | None = None,
                 priority: str = "normal", assignee: str | None = None,
                 payload: dict[str, Any] | None = None, dedupe_key: str | None = None) -> str:
        task_id = new_id("task")
        with self.tx() as cx:
            try:
                cx.execute(
                    "INSERT INTO tasks(id,kind,title,detail,subject_ref,priority,assignee,payload,"
                    "created_at,dedupe_key) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (task_id, kind, title, detail, subject_ref, priority, assignee,
                     json.dumps(payload or {}, default=str), iso(), dedupe_key),
                )
            except sqlite3.IntegrityError:
                row = cx.execute("SELECT id FROM tasks WHERE dedupe_key=?", (dedupe_key,)).fetchone()
                return row["id"] if row else task_id
        return task_id

    def resolve_task(self, task_id: str) -> None:
        with self.tx() as cx:
            cx.execute("UPDATE tasks SET status='done', resolved_at=? WHERE id=?", (iso(), task_id))

    def open_tasks(self, kind: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM tasks WHERE status='open'"
        args: tuple[Any, ...] = ()
        if kind:
            q += " AND kind=?"
            args = (kind,)
        rows = self._conn.execute(q + " ORDER BY created_at", args).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ decisions
    def record_decision(self, match_id: str, decision: str, actor: str, note: str = "") -> bool:
        """Idempotent human decision. Re-approving the same match is a no-op."""
        with self.tx() as cx:
            row = cx.execute("SELECT decision FROM decisions WHERE match_id=?", (match_id,)).fetchone()
            if row is not None:
                return row["decision"] == decision
            cx.execute(
                "INSERT INTO decisions(match_id,decision,actor,note,decided_at) VALUES(?,?,?,?,?)",
                (match_id, decision, actor, note, iso()),
            )
            return True

    def decision_for(self, match_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM decisions WHERE match_id=?", (match_id,)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------ reporting
    def counts(self) -> dict[str, int]:
        def one(q: str) -> int:
            return int(self._conn.execute(q).fetchone()[0])
        return {
            "idempotency_keys": one("SELECT COUNT(*) FROM idempotency"),
            "flow_runs": one("SELECT COUNT(*) FROM flow_runs"),
            "dead_letters_open": one("SELECT COUNT(*) FROM dead_letter WHERE resolved_at IS NULL"),
            "tasks_open": one("SELECT COUNT(*) FROM tasks WHERE status='open'"),
            "decisions": one("SELECT COUNT(*) FROM decisions"),
        }
