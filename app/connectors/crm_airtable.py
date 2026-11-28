"""Airtable CRM connector — the recommended live implementation.

Airtable free tier gives us eight tables in one base, which maps 1:1 onto the
system's entities. All writes to the CRM happen here first; Sheets is then
projected from these records by `app/flows/sheets_sync.py`.

Docs/events/matches live in their own Airtable tables, so the connector is a
thin, stateless mapping layer: no local shadow copy of client data is kept
(that would create a second source of truth).

Field names are defined once in FIELD_MAP so the CRM schema doc and the code
cannot drift.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from app.connectors.base import CRMConnector
from app.connectors.http import HttpTransport
from app.core.errors import NotFound, PermanentError
from app.core.models import (
    Client, DimensionScore, Employer, FollowUp, Interview, Job, Match, Outreach,
    WorkHistoryEntry, now_iso,
)

log = logging.getLogger("jpa.crm.airtable")

API = "https://api.airtable.com/v0"

# Canonical field -> Airtable column name
FIELD_MAP: dict[str, dict[str, str]] = {
    "clients": {
        "client_id": "Client ID", "client_code": "Client Code", "dedupe_key": "Dedupe Key",
        "full_name": "Full Name", "email": "Email", "phone": "Phone", "location": "Location",
        "postcode": "Postcode", "skills": "Skills", "certifications": "Certifications",
        "availability": "Availability", "schedule_constraints": "Schedule Constraints",
        "transport": "Transport", "max_commute_minutes": "Max Commute Minutes",
        "languages": "Languages", "barriers": "Barriers", "accommodations": "Accommodations",
        "preferred_job_types": "Preferred Job Types", "salary_expectation": "Salary Expectation",
        "salary_currency": "Salary Currency", "consent_share_cv": "Consent Share CV",
        "consent_text_version": "Consent Version", "consent_at": "Consent At",
        "pipeline_stage": "Pipeline Stage", "cv_document_id": "CV Document ID",
        "cv_generated_at": "CV Generated At", "cv_version": "CV Version",
        "source": "Source", "work_history": "Work History", "created_at": "Created At",
        "updated_at": "Updated At",
    },
    "jobs": {
        "job_id": "Job ID", "title": "Title", "normalized_title": "Normalized Title",
        "employer_name": "Employer", "location_city": "City", "location_region": "Region",
        "postcode": "Postcode", "description": "Description", "url": "URL",
        "source": "Primary Source", "sources": "Sources", "salary_min": "Salary Min",
        "salary_max": "Salary Max", "contract_type": "Contract Type", "schedule": "Schedule",
        "required_skills": "Required Skills", "required_certifications": "Required Certs",
        "dedupe_fingerprint": "Dedupe Fingerprint", "posted_at": "Posted At",
    },
    "matches": {
        "match_id": "Match ID", "client_id": "Client ID", "job_id": "Job ID",
        "client_code": "Client Code", "job_title": "Job Title",
        "employer_name": "Employer", "score": "Score", "band": "Band",
        "reasons": "Reasons", "gaps": "Gaps", "missing_certifications": "Missing Certs",
        "certification_away": "One Cert Away", "status": "Status", "run_id": "Run ID",
        "scored_at": "Scored At",
    },
    "outreach": {
        "outreach_id": "Outreach ID", "client_id": "Client ID", "match_id": "Match ID",
        "job_id": "Job ID", "recipient_kind": "Recipient Kind", "recipient": "Recipient",
        "subject": "Subject", "status": "Status", "provider_message_id": "Message ID",
        "approval_required": "Approval Required", "approved_by": "Approved By",
        "sent_at": "Sent At", "dedupe_key": "Dedupe Key",
    },
    "interviews": {
        "interview_id": "Interview ID", "client_id": "Client ID", "match_id": "Match ID",
        "job_id": "Job ID", "employer_name": "Employer", "job_title": "Job Title",
        "starts_at": "Starts At", "ends_at": "Ends At", "meet_link": "Meet Link",
        "calendar_event_id": "Calendar Event ID", "status": "Status", "dedupe_key": "Dedupe Key",
    },
    "followups": {
        "followup_id": "FollowUp ID", "client_id": "Client ID", "kind": "Kind",
        "due_at": "Due At", "days_marker": "Day Marker", "job_id": "Job ID",
        "status": "Status", "outcome": "Outcome", "dedupe_key": "Dedupe Key",
    },
    "employers": {
        "employer_id": "Employer ID", "name": "Name", "contact_name": "Contact Name",
        "contact_email": "Contact Email", "phone": "Phone", "location": "Location",
        "sector": "Sector", "dedupe_key": "Dedupe Key",
    },
    "tasks": {
        "task_id": "Task ID", "kind": "Kind", "title": "Title", "detail": "Detail",
        "subject_ref": "Subject Ref", "priority": "Priority", "status": "Status",
        "assignee": "Assignee",
    },
}


def _list_to_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return "" if value is None else str(value)


def _text_to_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if not value:
        return []
    return [v.strip() for v in str(value).split(",") if v.strip()]


class AirtableCRM(CRMConnector):  # type: ignore[misc]
    name = "airtable"

    def __init__(self, *, base_id: str, api_key: str, tables: dict[str, str],
                 transport: HttpTransport | None = None) -> None:
        if not base_id or not api_key:
            raise PermanentError("Airtable requires AIRTABLE_BASE_ID and AIRTABLE_API_KEY")
        self.base_id = base_id
        self._api_key = api_key
        self.tables = tables
        self.http = transport or HttpTransport()

    # --------------------------------------------------------------- plumbing
    def _url(self, table_key: str) -> str:
        table = self.tables.get(table_key, table_key)
        return f"{API}/{self.base_id}/{table}"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

    def _req(self, method: str, table_key: str, *, url_suffix: str = "",
             **kw: Any) -> dict[str, Any]:
        fn: Callable[..., dict[str, Any]] = getattr(self.http, method)
        return fn(self._url(table_key) + url_suffix, headers=self._headers(), **kw)

    def _list_all(self, table_key: str, formula: str | None = None) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        params: dict[str, Any] = {"pageSize": 100}
        if formula:
            params["filterByFormula"] = formula
        while True:
            page = self._req("get", table_key, params=params)
            records.extend(page.get("records", []))
            offset = page.get("offset")
            if not offset:
                break
            params["offset"] = offset
        return records

    def _to_record(self, table_key: str, obj: dict[str, Any]) -> dict[str, Any]:
        fmap = FIELD_MAP[table_key]
        fields: dict[str, Any] = {}
        for attr, column in fmap.items():
            if attr not in obj:
                continue
            value = obj[attr]
            if isinstance(value, (list, tuple)) and attr not in {"work_history"}:
                value = _list_to_text(value)
            if isinstance(value, list) and attr == "work_history":
                value = "\n".join(
                    (f"{w.get('job_title','')} at {w.get('employer','')} "
                     f"({w.get('start','')}–{w.get('end','')}): {w.get('duties','')}").strip()
                    if isinstance(w, dict) else str(w) for w in value
                )
            if value in (None, ""):
                continue
            fields[column] = value
        return {"fields": fields}

    def _from_record(self, table_key: str, rec: dict[str, Any]) -> dict[str, Any]:
        fmap = FIELD_MAP[table_key]
        out: dict[str, Any] = {}
        rev = {v: k for k, v in fmap.items()}
        for column, value in (rec.get("fields") or {}).items():
            attr = rev.get(column)
            if attr:
                out[attr] = value
        out.setdefault("_record_id", rec.get("id"))
        return out

    def _find(self, table_key: str, dedupe_key: str) -> dict[str, Any] | None:
        escaped = dedupe_key.replace("'", "\\'")
        records = self._list_all(table_key, formula=f"{{Dedupe Key}}='{escaped}'")
        return records[0] if records else None

    def _insert(self, table_key: str, obj: dict[str, Any]) -> dict[str, Any]:
        body = self._to_record(table_key, obj)
        resp = self._req("post", table_key, json_body={"records": [body], "typecast": True})
        return resp["records"][0]

    def _update(self, table_key: str, record_id: str, obj: dict[str, Any]) -> dict[str, Any]:
        body = self._to_record(table_key, obj)
        resp = self._req("patch", table_key, json_body={"records": [{"id": record_id, **body}],
                                                       "typecast": True})
        return resp["records"][0]

    # ---------------------------------------------------------------- clients
    def find_client_by_key(self, dedupe_key: str) -> Client | None:
        rec = self._find("clients", dedupe_key)
        if not rec:
            return None
        data = self._from_record("clients", rec)
        data["work_history"] = [WorkHistoryEntry(duties=line) for line in
                                str(data.get("work_history", "")).splitlines() if line.strip()]
        data.setdefault("full_name", "")
        data.setdefault("client_code", "")
        data.setdefault("client_id", "")
        client = Client.from_dict(data)
        client.__dict__["_record_id"] = rec["id"]
        return client

    def get_client(self, client_id: str) -> Client | None:
        escaped = client_id.replace("'", "\\'")
        records = self._list_all("clients", formula=f"{{Client ID}}='{escaped}'")
        if not records:
            return None
        return self.find_client_by_key(
            (records[0].get("fields") or {}).get("Dedupe Key", "")
        )

    def list_clients(self) -> list[Client]:
        out = []
        for rec in self._list_all("clients"):
            data = self._from_record("clients", rec)
            data["work_history"] = [WorkHistoryEntry(duties=line) for line in
                                    str(data.get("work_history", "")).splitlines() if line.strip()]
            for required in ("client_id", "client_code", "full_name"):
                data.setdefault(required, "")
            out.append(Client.from_dict(data))
        return out

    def upsert_client(self, client: Client) -> Client:
        existing = self._find("clients", client.dedupe_key)
        payload = client.to_dict()
        if existing:
            merged = {**self._from_record("clients", existing), **payload}
            merged["updated_at"] = now_iso()
            self._update("clients", existing["id"], merged)
            return Client.from_dict(merged)
        payload["created_at"] = payload.get("created_at") or now_iso()
        payload["updated_at"] = now_iso()
        self._insert("clients", payload)
        return client

    def update_client(self, client_id: str, fields: dict[str, Any]) -> Client:
        existing = self.get_client(client_id)
        if not existing:
            raise NotFound(f"client {client_id} not found in Airtable")
        data = existing.to_dict()
        data.update({k: v for k, v in fields.items() if k in Client.__dataclass_fields__})
        data["updated_at"] = now_iso()
        rec = self._find("clients", existing.dedupe_key)
        if rec:
            self._update("clients", rec["id"], data)
        return Client.from_dict(data)

    def next_client_sequence(self) -> int:
        # Deterministic from record count; collisions are prevented by the
        # dedupe key, and codes are cosmetic labels.
        return len(self._list_all("clients")) + 1

    # ------------------------------------------------------ employers / jobs
    def upsert_employer(self, employer: Employer) -> Employer:
        existing = self._find("employers", employer.dedupe_key)
        if existing:
            return employer
        self._insert("employers", {**employer.__dict__, "created_at": now_iso()})
        return employer

    def list_employers(self) -> list[Employer]:
        out = []
        for rec in self._list_all("employers"):
            data = self._from_record("employers", rec)
            for req in ("employer_id", "name", "dedupe_key"):
                data.setdefault(req, "")
            out.append(Employer(**{k: v for k, v in data.items() if not k.startswith("_")}))
        return out

    def upsert_job(self, job: Job) -> Job:
        existing = self._find("jobs", job.dedupe_fingerprint)
        if not existing:
            # a reworded title changes the fingerprint but not the vacancy: look
            # it up on the stable job_id so we update instead of duplicating
            escaped = job.job_id.replace("'", "\\'")
            records = self._list_all("jobs", formula=f"{{Job ID}}='{escaped}'")
            existing = records[0] if records else None
        if existing:
            current = self._from_record("jobs", existing)
            sources = sorted(set(_text_to_list(current.get("sources"))) | set(job.sources or [job.source]))
            # first-sighting identity wins; provider-editable fields refresh
            merged = {**current, **job.to_dict(), "sources": sources,
                      "job_id": current.get("job_id") or job.job_id,
                      "dedupe_fingerprint": current.get("dedupe_fingerprint") or job.dedupe_fingerprint}
            self._update("jobs", existing["id"], merged)
            return Job(**{**merged, "sources": sources})
        self._insert("jobs", job.to_dict())
        return job

    def get_job(self, job_id: str) -> Job | None:
        escaped = job_id.replace("'", "\\'")
        records = self._list_all("jobs", formula=f"{{Job ID}}='{escaped}'")
        if not records:
            return None
        data = self._from_record("jobs", records[0])
        return Job(**{k: v for k, v in data.items() if not k.startswith("_")})

    def list_jobs(self) -> list[Job]:
        out = []
        for rec in self._list_all("jobs"):
            data = self._from_record("jobs", rec)
            for req in ("job_id", "title", "normalized_title", "employer_name",
                        "location_city", "dedupe_fingerprint"):
                data.setdefault(req, "")
            out.append(Job(**{k: v for k, v in data.items() if not k.startswith("_")}))
        return out

    # --------------------------------------------------------------- matches
    def save_match(self, match: Match) -> Match:
        key = f"match:{match.client_id}:{match.job_id}"
        existing = self._find("matches", key)
        payload = {**match.to_dict(), "dedupe_key": key}
        payload.pop("dimensions", None)
        if existing:
            current = self._from_record("matches", existing)
            payload["status"] = current.get("status", match.status)
            payload["match_id"] = current.get("match_id", match.match_id)
            self._update("matches", existing["id"], payload)
            match.match_id = payload["match_id"]
            match.status = payload["status"]
            return match
        self._insert("matches", payload)
        return match

    def get_match(self, match_id: str) -> Match | None:
        escaped = match_id.replace("'", "\\'")
        records = self._list_all("matches", formula=f"{{Match ID}}='{escaped}'")
        if not records:
            return None
        return self._match(records[0])

    def _match(self, rec: dict[str, Any]) -> Match:
        data = self._from_record("matches", rec)
        data["reasons"] = _text_to_list(data.get("reasons"))
        data["gaps"] = _text_to_list(data.get("gaps"))
        data["missing_certifications"] = _text_to_list(data.get("missing_certifications"))
        data["dimensions"] = [DimensionScore(**d) for d in data.get("dimensions") or []]
        allowed = {f for f in Match.__dataclass_fields__}
        data = {k: v for k, v in data.items() if k in allowed}
        for req, default in (("match_id", ""), ("client_id", ""), ("job_id", ""),
                             ("client_code", ""), ("job_title", ""), ("employer_name", ""),
                             ("score", 0.0), ("band", "")):
            data.setdefault(req, default)
        return Match(**data)

    def list_matches(self, client_id: str | None = None) -> list[Match]:
        formula = None
        if client_id:
            formula = f"{{Client ID}}='{client_id.replace(chr(39), chr(92) + chr(39))}'"
        return [self._match(r) for r in self._list_all("matches", formula)]

    def delete_match(self, match_id: str) -> bool:
        escaped = match_id.replace("'", "\\'")
        records = self._list_all("matches", formula=f"{{Match ID}}='{escaped}'")
        if not records:
            return False
        for rec in records:
            self._req("delete", "matches", url_suffix=f"/{rec['id']}")
        return True

    # --------------------------------------------------------------- outreach
    def save_outreach(self, outreach: Outreach) -> Outreach:
        existing = self._find("outreach", outreach.dedupe_key)
        payload = {k: v for k, v in outreach.__dict__.items() if k != "body"}
        if existing:
            current = self._from_record("outreach", existing)
            payload["status"] = current.get("status", outreach.status)
            self._update("outreach", existing["id"], payload)
            return outreach
        self._insert("outreach", payload)
        return outreach

    def list_outreach(self, match_id: str | None = None) -> list[Outreach]:
        formula = f"{{Match ID}}='{match_id}'" if match_id else None
        out = []
        for rec in self._list_all("outreach", formula):
            data = self._from_record("outreach", rec)
            data = {k: v for k, v in data.items() if k in Outreach.__dataclass_fields__}
            data.setdefault("outreach_id", "")
            for req in ("client_id", "match_id", "job_id"):
                data.setdefault(req, "")
            out.append(Outreach(**data))
        return out

    # ------------------------------------------------------------- interviews
    def save_interview(self, interview: Interview) -> Interview:
        existing = self._find("interviews", interview.dedupe_key)
        payload = dict(interview.__dict__)
        if existing:
            self._update("interviews", existing["id"], payload)
        else:
            self._insert("interviews", payload)
        return interview

    def list_interviews(self, client_id: str | None = None) -> list[Interview]:
        formula = f"{{Client ID}}='{client_id}'" if client_id else None
        out = []
        for rec in self._list_all("interviews", formula):
            data = self._from_record("interviews", rec)
            data = {k: v for k, v in data.items() if k in Interview.__dataclass_fields__}
            for req in ("interview_id", "client_id", "match_id", "job_id",
                        "employer_name", "job_title", "dedupe_key"):
                data.setdefault(req, "")
            out.append(Interview(**data))
        return out

    # -------------------------------------------------------------- followups
    def save_followup(self, followup: FollowUp) -> FollowUp:
        existing = self._find("followups", followup.dedupe_key)
        payload = {k: v for k, v in followup.__dict__.items() if k != "responses"}
        if existing:
            self._update("followups", existing["id"], payload)
        else:
            self._insert("followups", payload)
        return followup

    def list_followups(self, client_id: str | None = None, status: str | None = None) -> list[FollowUp]:
        formula = f"{{Client ID}}='{client_id}'" if client_id else None
        out = []
        for rec in self._list_all("followups", formula):
            data = self._from_record("followups", rec)
            data = {k: v for k, v in data.items() if k in FollowUp.__dataclass_fields__}
            for req in ("followup_id", "client_id", "kind", "dedupe_key"):
                data.setdefault(req, "")
            f = FollowUp(**data)
            if status is None or f.status == status:
                out.append(f)
        return out

    # ------------------------------------------------------------- documents
    def attach_document(self, client_id: str, doc: dict[str, Any]) -> dict[str, Any]:
        """CVs live in the client record (attachment field) + Drive/local path."""
        client = self.get_client(client_id)
        if client:
            rec = self._find("clients", client.dedupe_key)
            if rec:
                self._update("clients", rec["id"], {
                    "cv_document_id": doc.get("document_id", ""),
                    "cv_generated_at": doc.get("created_at", now_iso()),
                    "cv_version": (client.cv_version or 0) + 1,
                })
        return doc

    def list_documents(self, client_id: str) -> list[dict[str, Any]]:
        return []  # Airtable keeps one CV per client; history is in the audit log

    def log_event(self, event: dict[str, Any]) -> dict[str, Any]:
        self._insert(self.tables.get("events", "FlowEvents"), {
            "event_id": event.get("event_id", ""),
            "client_id": event.get("entity_id", ""),
            "action": event.get("action", ""),
            "created_at": event.get("created_at", now_iso()),
            "detail": str(event.get("payload", "")),
            "dedupe_key": event.get("event_id", ""),
        }) if "events" in self.tables else None
        return event

    def list_events(self, entity_id: str | None = None) -> list[dict[str, Any]]:
        return []

    def add_task(self, task: dict[str, Any]) -> dict[str, Any]:
        payload = {**task, "dedupe_key": task.get("task_id") or task.get("subject_ref", "")}
        self._insert("tasks", payload)
        return task

    def list_tasks(self, status: str = "open") -> list[dict[str, Any]]:
        formula = f"{{Status}}='{status}'" if status != "all" else None
        return [self._from_record("tasks", r) for r in self._list_all("tasks", formula)]
