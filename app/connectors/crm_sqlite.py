"""SQLite-backed CRM: the demo/offline implementation of CRMConnector.

It is also usable as a *mirror* behind the Airtable/HubSpot connectors so the
specialist dashboard and the test-suite can read everything locally without
hitting a rate-limited API.

Guarantees that matter for the spec:
  * `upsert_client` is keyed on `dedupe_key` -> re-running intake cannot create
    a second client for the same human (unique index, not application logic).
  * `save_match`, `save_outreach`, `save_interview`, `save_followup` are keyed
    on their own dedupe keys -> flows are re-runnable.
  * documents + events are append-only.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from app.core.errors import NotFound
from app.core.models import (
    Client, Employer, FollowUp, Interview, Job, Match, Outreach,
    DimensionScore, WorkHistoryEntry, now_iso,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    client_id TEXT PRIMARY KEY, client_code TEXT NOT NULL, dedupe_key TEXT NOT NULL UNIQUE,
    data TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS employers (
    employer_id TEXT PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE, data TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY, dedupe_fingerprint TEXT NOT NULL UNIQUE, data TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS matches (
    match_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, job_id TEXT NOT NULL,
    dedupe_key TEXT NOT NULL UNIQUE, data TEXT NOT NULL, scored_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_matches_client ON matches(client_id);
CREATE TABLE IF NOT EXISTS outreach (
    outreach_id TEXT PRIMARY KEY, client_id TEXT, match_id TEXT, dedupe_key TEXT NOT NULL UNIQUE,
    data TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS interviews (
    interview_id TEXT PRIMARY KEY, client_id TEXT, dedupe_key TEXT NOT NULL UNIQUE,
    data TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS followups (
    followup_id TEXT PRIMARY KEY, client_id TEXT, dedupe_key TEXT NOT NULL UNIQUE,
    data TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    document_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, kind TEXT, filename TEXT,
    path TEXT, sha256 TEXT, meta TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY, entity TEXT, entity_id TEXT, action TEXT,
    payload TEXT, run_id TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY, kind TEXT, title TEXT, detail TEXT, subject_ref TEXT,
    priority TEXT, status TEXT, payload TEXT, created_at TEXT NOT NULL, resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


# match lifecycle: a rescore must never walk a human decision backwards
STATUS_RANK = {"recommended": 0, "approved": 1, "shared": 2}


def _merge_status(existing: str | None, incoming: str) -> str:
    if existing == "declined" or incoming == "declined":
        return "declined"
    return incoming if STATUS_RANK.get(incoming, -1) > STATUS_RANK.get(existing or "", -1) \
        else (existing or incoming)


def _dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, sort_keys=True)


class SqliteCRM:
    name = "sqlite"

    def __init__(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.path = p
        self._lock = threading.RLock()
        self._cx = sqlite3.connect(str(p), check_same_thread=False, isolation_level=None)
        self._cx.row_factory = sqlite3.Row
        self._cx.execute("PRAGMA journal_mode=WAL")
        self._cx.executescript(SCHEMA)

    # ------------------------------------------------------------------ utils
    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._cx.execute(sql, args).fetchall()

    def _x(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self._cx.execute(sql, args)

    # --------------------------------------------------------------- clients
    def find_client_by_key(self, dedupe_key: str) -> Client | None:
        rows = self._q("SELECT data FROM clients WHERE dedupe_key=?", (dedupe_key,))
        return Client.from_dict(json.loads(rows[0]["data"])) if rows else None

    def find_client_by_email_or_phone(self, email: str, phone: str) -> Client | None:
        for key in (f"email:{email}" if email else "", f"phone:{phone}" if phone else ""):
            if not key:
                continue
            found = self.find_client_by_key(key)
            if found:
                return found
        rows = self._q("SELECT data FROM clients")
        for row in rows:
            c = Client.from_dict(json.loads(row["data"]))
            if (email and c.email_normalized == email) or (phone and c.phone_normalized == phone):
                return c
        return None

    def get_client(self, client_id: str) -> Client | None:
        rows = self._q("SELECT data FROM clients WHERE client_id=?", (client_id,))
        return Client.from_dict(json.loads(rows[0]["data"])) if rows else None

    def list_clients(self) -> list[Client]:
        return [Client.from_dict(json.loads(r["data"]))
                for r in self._q("SELECT data FROM clients ORDER BY created_at")]

    def next_client_sequence(self) -> int:
        rows = self._q("SELECT v FROM meta WHERE k='client_seq'")
        seq = int(rows[0]["v"]) if rows else 0
        seq += 1
        self._x("INSERT INTO meta(k,v) VALUES('client_seq',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (str(seq),))
        return seq

    def upsert_client(self, client: Client) -> Client:
        existing = self.find_client_by_key(client.dedupe_key)
        if existing:
            # merge: never lose data, never duplicate. Non-empty incoming wins.
            merged = existing.to_dict()
            for k, v in client.to_dict().items():
                if k in {"client_id", "client_code", "created_at"}:
                    continue
                if v not in (None, "", [], {}, 0) or k in {"consent_share_cv"}:
                    merged[k] = v
            merged["updated_at"] = now_iso()
            merged["work_history"] = [
                w if isinstance(w, dict) else {"duties": str(w)} for w in merged["work_history"]
            ]
            out = Client.from_dict(merged)
            self._x("UPDATE clients SET data=?, updated_at=? WHERE client_id=?",
                    (_dumps(out.to_dict()), out.updated_at, out.client_id))
            return out
        client.created_at = client.created_at or now_iso()
        client.updated_at = now_iso()
        self._x(
            "INSERT INTO clients(client_id,client_code,dedupe_key,data,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (client.client_id, client.client_code, client.dedupe_key, _dumps(client.to_dict()),
             client.created_at, client.updated_at),
        )
        return client

    def update_client(self, client_id: str, fields: dict[str, Any]) -> Client:
        client = self.get_client(client_id)
        if not client:
            raise NotFound(f"client {client_id} not found")
        data = client.to_dict()
        data.update({k: v for k, v in fields.items() if k in Client.__dataclass_fields__})
        data["updated_at"] = now_iso()
        updated = Client.from_dict(data)
        self._x("UPDATE clients SET data=?, updated_at=? WHERE client_id=?",
                (_dumps(updated.to_dict()), updated.updated_at, client_id))
        return updated

    # ------------------------------------------------------ employers / jobs
    def upsert_employer(self, employer: Employer) -> Employer:
        rows = self._q("SELECT data FROM employers WHERE dedupe_key=?", (employer.dedupe_key,))
        if rows:
            return Employer(**json.loads(rows[0]["data"]))
        self._x("INSERT INTO employers(employer_id,dedupe_key,data,created_at) VALUES(?,?,?,?)",
                (employer.employer_id, employer.dedupe_key, _dumps(employer.__dict__),
                 employer.created_at or now_iso()))
        return employer

    def list_employers(self) -> list[Employer]:
        return [Employer(**json.loads(r["data"])) for r in self._q("SELECT data FROM employers")]

    def upsert_job(self, job: Job) -> Job:
        rows = self._q("SELECT data FROM jobs WHERE dedupe_fingerprint=?",
                       (job.dedupe_fingerprint,))
        if not rows and job.job_identity:
            # A vacancy whose title was reworded gets a new fingerprint (and so a
            # new job_id), but it is still the same vacancy. Find it on the
            # semantic identity so a provider-side edit updates the existing row
            # instead of inserting a second job — and therefore a second match for
            # the same client on the next daily sweep.
            rows = self._q(
                "SELECT data FROM jobs WHERE json_extract(data,'$.job_identity')=?",
                (job.job_identity,))
        if rows:
            existing = json.loads(rows[0]["data"])
            # merge multi-source provenance instead of duplicating the vacancy
            srcs = sorted(set(existing.get("sources", [])) | set(job.sources or [job.source]))
            ids = {**(existing.get("source_ids") or {}), **(job.source_ids or {})}
            existing["sources"] = srcs
            existing["source_ids"] = ids
            existing["seen_at"] = now_iso()
            # keep the identity of the first sighting: job_id and the fingerprint
            # that the matches table is already keyed on
            for k in ("job_id", "dedupe_fingerprint"):
                existing[k] = existing.get(k) or getattr(job, k, None)
            # refresh the fields a provider can legitimately change
            for k in ("title", "normalized_title", "url", "salary_min", "salary_max",
                      "contract_type", "posted_at", "lat", "lon"):
                if getattr(job, k, None) not in (None, "", []):
                    existing[k] = getattr(job, k)
            # descriptions get re-written by providers (bonus offers, closing
            # dates); take the fresh copy when it is substantive
            if getattr(job, "description", "") and \
                    str(job.description).strip() != str(existing.get("description") or "").strip():
                existing["description"] = job.description
            for k in ("location_city", "postcode"):
                if not existing.get(k) and getattr(job, k, None):
                    existing[k] = getattr(job, k)
            self._x("UPDATE jobs SET data=?, updated_at=? WHERE dedupe_fingerprint=?",
                    (_dumps(existing), now_iso(), existing["dedupe_fingerprint"]))
            return Job(**existing)
        self._x(
            "INSERT INTO jobs(job_id,dedupe_fingerprint,data,created_at,updated_at) VALUES(?,?,?,?,?)",
            (job.job_id, job.dedupe_fingerprint, _dumps(job.to_dict()), now_iso(), now_iso()),
        )
        return job

    def get_job(self, job_id: str) -> Job | None:
        rows = self._q("SELECT data FROM jobs WHERE job_id=?", (job_id,))
        return Job(**json.loads(rows[0]["data"])) if rows else None

    def list_jobs(self) -> list[Job]:
        return [Job(**json.loads(r["data"])) for r in self._q("SELECT data FROM jobs ORDER BY created_at")]

    # -------------------------------------------------------------- matches
    @staticmethod
    def match_dedupe_key(client_id: str, job_id: str) -> str:
        return f"match:{client_id}:{job_id}"

    def save_match(self, match: Match) -> Match:
        key = self.match_dedupe_key(match.client_id, match.job_id)
        rows = self._q("SELECT data FROM matches WHERE dedupe_key=?", (key,))
        if rows:
            existing = json.loads(rows[0]["data"])
            # keep the human decision + status across re-scores
            match.match_id = existing["match_id"]
            match.status = _merge_status(existing.get("status"), match.status)
        self._x(
            "INSERT INTO matches(match_id,client_id,job_id,dedupe_key,data,scored_at)"
            " VALUES(?,?,?,?,?,?) ON CONFLICT(dedupe_key) DO UPDATE SET data=excluded.data,"
            " scored_at=excluded.scored_at",
            (match.match_id, match.client_id, match.job_id, key, _dumps(match.to_dict()),
             match.scored_at or now_iso()),
        )
        return match

    @staticmethod
    def _match_from(data: dict[str, Any]) -> Match:
        data = dict(data)
        data["dimensions"] = [DimensionScore(**d) for d in data.get("dimensions", [])]
        return Match(**data)

    def get_match(self, match_id: str) -> Match | None:
        rows = self._q("SELECT data FROM matches WHERE match_id=?", (match_id,))
        return self._match_from(json.loads(rows[0]["data"])) if rows else None

    def list_matches(self, client_id: str | None = None) -> list[Match]:
        if client_id:
            rows = self._q("SELECT data FROM matches WHERE client_id=? ORDER BY scored_at DESC",
                           (client_id,))
        else:
            rows = self._q("SELECT data FROM matches ORDER BY scored_at DESC")
        return [self._match_from(json.loads(r["data"])) for r in rows]

    def delete_match(self, match_id: str) -> bool:
        """Remove a match row. Used only to collapse *exact* duplicates that were
        created before job identity was stabilised; a match carrying a human
        decision or outreach is never deleted (asserted by the caller)."""
        before = self._q("SELECT match_id FROM matches WHERE match_id=?", (match_id,))
        if not before:
            return False
        self._x("DELETE FROM matches WHERE match_id=?", (match_id,))
        return True

    # ------------------------------------------------------------- outreach
    def save_outreach(self, outreach: Outreach) -> Outreach:
        rows = self._q("SELECT data FROM outreach WHERE dedupe_key=?", (outreach.dedupe_key,))
        if rows:
            existing = json.loads(rows[0]["data"])
            outreach.outreach_id = existing["outreach_id"]
            if existing.get("status") == "sent" and outreach.status != "sent":
                outreach.status = "sent"
                outreach.provider_message_id = existing.get("provider_message_id", "")
                outreach.sent_at = existing.get("sent_at", "")
        self._x(
            "INSERT INTO outreach(outreach_id,client_id,match_id,dedupe_key,data,created_at)"
            " VALUES(?,?,?,?,?,?) ON CONFLICT(dedupe_key) DO UPDATE SET data=excluded.data",
            (outreach.outreach_id, outreach.client_id, outreach.match_id, outreach.dedupe_key,
             _dumps(outreach.__dict__), outreach.created_at or now_iso()),
        )
        return outreach

    def list_outreach(self, match_id: str | None = None) -> list[Outreach]:
        if match_id:
            rows = self._q("SELECT data FROM outreach WHERE match_id=? ORDER BY created_at",
                           (match_id,))
        else:
            rows = self._q("SELECT data FROM outreach ORDER BY created_at")
        return [Outreach(**json.loads(r["data"])) for r in rows]

    # ------------------------------------------------------------ interviews
    def save_interview(self, interview: Interview) -> Interview:
        rows = self._q("SELECT data FROM interviews WHERE dedupe_key=?", (interview.dedupe_key,))
        if rows:
            existing = json.loads(rows[0]["data"])
            interview.interview_id = existing["interview_id"]
            for k in ("calendar_event_id", "meet_link"):
                if existing.get(k) and not getattr(interview, k):
                    setattr(interview, k, existing[k])
        self._x(
            "INSERT INTO interviews(interview_id,client_id,dedupe_key,data,created_at)"
            " VALUES(?,?,?,?,?) ON CONFLICT(dedupe_key) DO UPDATE SET data=excluded.data",
            (interview.interview_id, interview.client_id, interview.dedupe_key,
             _dumps(interview.__dict__), interview.created_at or now_iso()),
        )
        return interview

    def list_interviews(self, client_id: str | None = None) -> list[Interview]:
        if client_id:
            rows = self._q("SELECT data FROM interviews WHERE client_id=?", (client_id,))
        else:
            rows = self._q("SELECT data FROM interviews")
        return [Interview(**json.loads(r["data"])) for r in rows]

    # ------------------------------------------------------------- followups
    def save_followup(self, followup: FollowUp) -> FollowUp:
        rows = self._q("SELECT data FROM followups WHERE dedupe_key=?", (followup.dedupe_key,))
        if rows:
            existing = json.loads(rows[0]["data"])
            followup.followup_id = existing["followup_id"]
            for k in ("status", "outcome", "responses"):
                if existing.get(k) and getattr(followup, k) in ("pending", "", {}):
                    setattr(followup, k, existing[k])
        self._x(
            "INSERT INTO followups(followup_id,client_id,dedupe_key,data,created_at)"
            " VALUES(?,?,?,?,?) ON CONFLICT(dedupe_key) DO UPDATE SET data=excluded.data",
            (followup.followup_id, followup.client_id, followup.dedupe_key,
             _dumps(followup.__dict__), followup.created_at or now_iso()),
        )
        return followup

    def list_followups(self, client_id: str | None = None, status: str | None = None) -> list[FollowUp]:
        q, args = "SELECT data FROM followups WHERE 1=1", []
        if client_id:
            q += " AND client_id=?"
            args.append(client_id)
        rows = self._q(q + " ORDER BY created_at", tuple(args))
        out = [FollowUp(**json.loads(r["data"])) for r in rows]
        return [f for f in out if status is None or f.status == status]

    # ------------------------------------------------------- documents/events
    def attach_document(self, client_id: str, doc: dict[str, Any]) -> dict[str, Any]:
        doc = dict(doc)
        doc.setdefault("document_id", f"doc_{len(self.list_documents(client_id)) + 1:04d}")
        doc["client_id"] = client_id
        doc["created_at"] = now_iso()
        self._x(
            "INSERT INTO documents(document_id,client_id,kind,filename,path,sha256,meta,created_at)"
            " VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(document_id) DO UPDATE SET path=excluded.path",
            (doc["document_id"], client_id, doc.get("kind", "cv"), doc.get("filename", ""),
             doc.get("path", ""), doc.get("sha256", ""), _dumps(doc.get("meta", {})), doc["created_at"]),
        )
        return doc

    def list_documents(self, client_id: str) -> list[dict[str, Any]]:
        rows = self._q("SELECT * FROM documents WHERE client_id=? ORDER BY created_at", (client_id,))
        out = []
        for r in rows:
            d = dict(r)
            d["meta"] = json.loads(d.get("meta") or "{}")
            out.append(d)
        return out

    def log_event(self, event: dict[str, Any]) -> dict[str, Any]:
        eid = event.get("event_id") or f"evt_{len(self.list_events()) + 1:05d}"
        payload = {k: v for k, v in event.items() if k not in
                   {"event_id", "entity", "entity_id", "action", "run_id", "created_at", "payload"}}
        payload.update(event.get("payload") or {})
        self._x(
            "INSERT OR IGNORE INTO events(event_id,entity,entity_id,action,payload,run_id,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (eid, event.get("entity"), event.get("entity_id"), event.get("action"),
             _dumps(payload), event.get("run_id"), event.get("created_at") or now_iso()),
        )
        return {"event_id": eid, **event}

    def list_events(self, entity_id: str | None = None) -> list[dict[str, Any]]:
        if entity_id:
            rows = self._q("SELECT * FROM events WHERE entity_id=? ORDER BY created_at", (entity_id,))
        else:
            rows = self._q("SELECT * FROM events ORDER BY created_at")
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d.get("payload") or "{}")
            out.append(d)
        return out

    # ----------------------------------------------------------------- tasks
    def add_task(self, task: dict[str, Any]) -> dict[str, Any]:
        tid = task.get("task_id") or f"task_{len(self.list_tasks('all')) + 1:05d}"
        self._x(
            "INSERT INTO tasks(task_id,kind,title,detail,subject_ref,priority,status,payload,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO NOTHING",
            (tid, task.get("kind"), task.get("title"), task.get("detail"),
             task.get("subject_ref"), task.get("priority", "normal"),
             task.get("status", "open"), _dumps(task.get("payload", {})), now_iso()),
        )
        return {**task, "task_id": tid}

    def list_tasks(self, status: str = "open") -> list[dict[str, Any]]:
        if status == "all":
            rows = self._q("SELECT * FROM tasks ORDER BY created_at")
        else:
            rows = self._q("SELECT * FROM tasks WHERE status=? ORDER BY created_at", (status,))
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d.get("payload") or "{}")
            out.append(d)
        return out

    def close(self) -> None:
        self._cx.close()
