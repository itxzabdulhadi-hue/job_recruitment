"""HubSpot CRM connector (free tier capable).

HubSpot free gives contacts + companies + tasks + notes. Pipeline stage lives on
the contact as a custom property (`jpa_pipeline_stage`), everything that is not
a native HubSpot object (jobs, matches, outreach, interviews, follow-ups) is
stored as a custom object OR — on the free tier, which has no custom objects —
as a note + a JSON property on the associated contact.

`HubSpotCRM` writes clients/employers/tasks natively, and delegates the rest to
an injected `LocalMirror` (the SQLite CRM) so the free tier still works. That
mirror is *derived* state, never authoritative for client identity: lookups
always hit `/crm/v3/objects/contacts/search` first.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from app.connectors.base import CRMConnector
from app.connectors.http import HttpTransport
from app.core.errors import PermanentError
from app.core.models import Client, Employer, FollowUp, Interview, Job, Match, Outreach, now_iso

log = logging.getLogger("jpa.crm.hubspot")
API = "https://api.hubapi.com"

# Standard + custom properties we rely on. Created once by `scripts/hubspot_setup`.
CONTACT_PROPS = {
    "client_id": "jpa_client_id",
    "client_code": "jpa_client_code",
    "dedupe_key": "jpa_dedupe_key",
    "full_name": "firstname",           # lastname written separately
    "email": "email",
    "phone": "phone",
    "location": "city",
    "postcode": "zip",
    "skills": "jpa_skills",
    "certifications": "jpa_certifications",
    "availability": "jpa_availability",
    "schedule_constraints": "jpa_schedule_constraints",
    "transport": "jpa_transport",
    "languages": "jpa_languages",
    "barriers": "jpa_barriers",
    "accommodations": "jpa_accommodations",
    "preferred_job_types": "jpa_job_types",
    "salary_expectation": "jpa_salary_expectation",
    "consent_share_cv": "jpa_consent_share_cv",
    "consent_at": "jpa_consent_at",
    "consent_text_version": "jpa_consent_version",
    "pipeline_stage": "jpa_pipeline_stage",
    "work_history": "jpa_work_history",
    "max_commute_minutes": "jpa_max_commute",
}


class HubSpotCRM(CRMConnector):  # type: ignore[misc]
    name = "hubspot"

    def __init__(self, *, token: str, mirror: CRMConnector, transport: HttpTransport | None = None):
        if not token:
            raise PermanentError("HubSpot requires HUBSPOT_TOKEN")
        self._token = token
        self.mirror = mirror
        self.http = transport or HttpTransport()

    # -------------------------------------------------------------- plumbing
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}

    def _req(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        fn: Callable[..., dict[str, Any]] = getattr(self.http, method)
        return fn(f"{API}{path}", headers=self._headers(), **kw)

    def _search_contact(self, dedupe_key: str) -> dict[str, Any] | None:
        body = {
            "filterGroups": [{"filters": [
                {"propertyName": CONTACT_PROPS["dedupe_key"], "operator": "EQ", "value": dedupe_key}
            ]}],
            "properties": list(dict.fromkeys(CONTACT_PROPS.values())),
            "limit": 1,
        }
        resp = self._req("post", "/crm/v3/objects/contacts/search", json_body=body)
        results = resp.get("results") or []
        return results[0] if results else None

    def _to_props(self, client: Client) -> dict[str, str]:
        props: dict[str, str] = {}
        parts = (client.full_name or "").split(" ", 1)
        props["firstname"] = parts[0]
        if len(parts) > 1:
            props["lastname"] = parts[1]
        for attr, prop in CONTACT_PROPS.items():
            if attr == "full_name":
                continue
            value = getattr(client, attr, None)
            if value in (None, "", []):
                continue
            if isinstance(value, list):
                value = ", ".join(str(v) for v in value)
            if isinstance(value, bool):
                value = "true" if value else "false"
            props[prop] = str(value)
        return props

    def _from_contact(self, contact: dict[str, Any]) -> Client:
        p = contact.get("properties", {}) or {}

        def get(attr: str, default: Any = "") -> Any:
            return p.get(CONTACT_PROPS.get(attr, attr), default) or default

        def as_list(v: Any) -> list[str]:
            return [x.strip() for x in str(v).split(",") if x.strip()]

        data = {
            "client_id": get("client_id"),
            "client_code": get("client_code"),
            "dedupe_key": get("dedupe_key"),
            "full_name": f"{p.get('firstname','')} {p.get('lastname','')}".strip(),
            "email": p.get("email", ""),
            "phone": p.get("phone", ""),
            "location": p.get("city", ""),
            "postcode": p.get("zip", ""),
            "skills": as_list(get("skills")),
            "certifications": as_list(get("certifications")),
            "availability": get("availability"),
            "schedule_constraints": get("schedule_constraints"),
            "transport": as_list(get("transport")),
            "languages": as_list(get("languages")),
            "barriers": get("barriers"),
            "accommodations": get("accommodations"),
            "preferred_job_types": as_list(get("preferred_job_types")),
            "salary_expectation": int(get("salary_expectation", 0) or 0) or None,
            "consent_share_cv": str(get("consent_share_cv")).lower() == "true",
            "consent_at": get("consent_at"),
            "consent_text_version": get("consent_text_version"),
            "pipeline_stage": get("pipeline_stage", "new_intake"),
            "work_history": [{"duties": line} for line in
                             str(get("work_history")).splitlines() if line.strip()],
            "max_commute_minutes": int(get("max_commute_minutes", 0) or 0) or None,
            "created_at": contact.get("createdAt", ""),
            "updated_at": contact.get("updatedAt", ""),
        }
        client = Client.from_dict(data)
        client.__dict__["_hs_id"] = contact.get("id")
        return client

    # ---------------------------------------------------------------- clients
    def find_client_by_key(self, dedupe_key: str) -> Client | None:
        contact = self._search_contact(dedupe_key)
        if contact:
            return self._from_contact(contact)
        return self.mirror.find_client_by_key(dedupe_key)

    def get_client(self, client_id: str) -> Client | None:
        mirrored = self.mirror.get_client(client_id)
        if mirrored:
            contact = self._search_contact(mirrored.dedupe_key)
            return self._from_contact(contact) if contact else mirrored
        return None

    def list_clients(self) -> list[Client]:
        out: list[Client] = []
        after: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 100,
                                      "properties": ",".join(dict.fromkeys(CONTACT_PROPS.values()))}
            if after:
                params["after"] = after
            page = self._req("get", "/crm/v3/objects/contacts", params=params)
            out.extend(self._from_contact(c) for c in page.get("results", []))
            after = (page.get("paging") or {}).get("next", {}).get("after")
            if not after:
                break
        return out

    def upsert_client(self, client: Client) -> Client:
        existing = self._search_contact(client.dedupe_key)
        props = self._to_props(client)
        if existing:
            self._req("patch", f"/crm/v3/objects/contacts/{existing['id']}",
                      json_body={"properties": props})
        else:
            self._req("post", "/crm/v3/objects/contacts", json_body={"properties": props})
        # mirror keeps the objects HubSpot free tier cannot hold
        self.mirror.upsert_client(client)
        return client

    def update_client(self, client_id: str, fields: dict[str, Any]) -> Client:
        current = self.mirror.get_client(client_id)
        if not current:
            raise PermanentError(f"client {client_id} unknown")
        data = current.to_dict()
        data.update({k: v for k, v in fields.items() if k in Client.__dataclass_fields__})
        data["updated_at"] = now_iso()
        return self.upsert_client(Client.from_dict(data))

    def next_client_sequence(self) -> int:
        return len(self.mirror.list_clients()) + 1

    # --------------------------------------------------------- pass-throughs
    # Employers/jobs/matches/outreach/interviews/follow-ups are not native
    # free-tier HubSpot objects -> they live in the mirror, with a note written
    # back to the contact so the specialist sees the pipeline in HubSpot.
    def upsert_employer(self, employer: Employer) -> Employer:
        return self.mirror.upsert_employer(employer)

    def list_employers(self) -> list[Employer]:
        return self.mirror.list_employers()

    def upsert_job(self, job: Job) -> Job:
        return self.mirror.upsert_job(job)

    def get_job(self, job_id: str) -> Job | None:
        return self.mirror.get_job(job_id)

    def list_jobs(self) -> list[Job]:
        return self.mirror.list_jobs()

    def save_match(self, match: Match) -> Match:
        saved = self.mirror.save_match(match)
        self._note(match.client_id, f"Match scored {match.score}/100 — {match.job_title} "
                                    f"@ {match.employer_name}")
        return saved

    def delete_match(self, match_id: str) -> bool:
        return self.mirror.delete_match(match_id)

    def get_match(self, match_id: str) -> Match | None:
        return self.mirror.get_match(match_id)

    def list_matches(self, client_id: str | None = None) -> list[Match]:
        return self.mirror.list_matches(client_id)

    def save_outreach(self, outreach: Outreach) -> Outreach:
        saved = self.mirror.save_outreach(outreach)
        self._note(outreach.client_id, f"Outreach {outreach.status} -> {outreach.recipient} "
                                       f"({outreach.recipient_kind})")
        return saved

    def list_outreach(self, match_id: str | None = None) -> list[Outreach]:
        return self.mirror.list_outreach(match_id)

    def save_interview(self, interview: Interview) -> Interview:
        saved = self.mirror.save_interview(interview)
        self._note(interview.client_id, f"Interview {interview.starts_at} — {interview.job_title}")
        return saved

    def list_interviews(self, client_id: str | None = None) -> list[Interview]:
        return self.mirror.list_interviews(client_id)

    def save_followup(self, followup: FollowUp) -> FollowUp:
        return self.mirror.save_followup(followup)

    def list_followups(self, client_id: str | None = None, status: str | None = None) -> list[FollowUp]:
        return self.mirror.list_followups(client_id, status)

    def attach_document(self, client_id: str, doc: dict[str, Any]) -> dict[str, Any]:
        saved = self.mirror.attach_document(client_id, doc)
        self._note(client_id, f"CV generated: {doc.get('filename')} "
                               f"(sha256 {str(doc.get('sha256',''))[:12]})")
        return saved

    def list_documents(self, client_id: str) -> list[dict[str, Any]]:
        return self.mirror.list_documents(client_id)

    def log_event(self, event: dict[str, Any]) -> dict[str, Any]:
        return self.mirror.log_event(event)

    def list_events(self, entity_id: str | None = None) -> list[dict[str, Any]]:
        return self.mirror.list_events(entity_id)

    def add_task(self, task: dict[str, Any]) -> dict[str, Any]:
        saved = self.mirror.add_task(task)
        self._req("post", "/crm/v3/objects/tasks", json_body={"properties": {
            "hs_task_subject": task.get("title", "Job Placement task"),
            "hs_task_body": task.get("detail", ""),
            "hs_task_status": "NOT_STARTED",
            "hs_task_priority": {"normal": "MEDIUM", "high": "HIGH", "low": "LOW"}.get(
                task.get("priority", "normal"), "MEDIUM"),
        }})
        return saved

    def list_tasks(self, status: str = "open") -> list[dict[str, Any]]:
        return self.mirror.list_tasks(status)

    # ------------------------------------------------------------------ notes
    def _note(self, client_id: str, body: str) -> None:
        client = self.mirror.get_client(client_id)
        if not client:
            return
        contact = self._search_contact(client.dedupe_key)
        if not contact:
            return
        try:
            self._req("post", "/crm/v3/objects/notes", json_body={
                "properties": {"hs_note_body": body, "hs_timestamp": now_iso()},
                "associations": [{
                    "to": {"id": contact["id"]},
                    "types": [{"associationCategory": "HUBSPOT_DEFINED",
                               "associationTypeId": 202}],
                }],
            })
        except Exception as exc:  # noqa: BLE001 - notes are best-effort telemetry
            log.warning("HubSpot note write failed (non-fatal): %s", exc)
