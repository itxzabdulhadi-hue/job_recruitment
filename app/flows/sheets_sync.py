"""One-way projection: CRM -> Sheets.

This is the ONLY module allowed to write to Sheets. It reads the CRM and rewrites
each tab, so:

  * there is no path by which a Sheets edit can become "truth";
  * a re-run is harmless (content hashes are compared, no-op writes are skipped);
  * the specialist gets a reporting view without ever hand-editing records.

Tabs (config: google.sheets.tabs)
  Clients    one row per client (caseload)
  Matches    one row per scored match (score + reasons + gaps)
  Pipeline   one row per client: stage counts and next action
  Outcomes   one row per placement/follow-up marker
  AuditTrail last N audit entries (read-only paper trail in the sheet itself)
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.core.audit import AuditLog
from app.core.context import AppContext
from app.core.models import Client, Job, Match

log = logging.getLogger("jpa.sheets_sync")

CLIENT_HEADERS = [
    "Client Code", "Full Name", "Email", "Phone", "Location", "Availability",
    "Skills", "Certifications", "Languages", "Preferred Job Types",
    "Salary Expectation", "Commute Limit (min)", "Transport",
    "Consent Status", "Consent Date", "Pipeline Stage", "CV Version",
    "CV Generated At", "Created At", "Updated At", "Client ID", "Match Count",
    "Top Match Score",
]
MATCH_HEADERS = [
    "Match ID", "Client Code", "Client Name", "Job Title", "Employer", "Location",
    "Score", "Band", "One Cert Away", "Reasons", "Gaps", "Status", "Job URL",
    "Scored At", "Run ID",
]
PIPELINE_HEADERS = [
    "Client Code", "Full Name", "Pipeline Stage", "Matches", "Approved", "Outreach Sent",
    "Interviews", "Next Action", "Updated At",
]
OUTCOME_HEADERS = [
    "Client Code", "Full Name", "Job Title", "Employer", "Stage", "Marker",
    "Due Date", "Status", "Outcome", "Logged At",
]
AUDIT_HEADERS = ["Timestamp", "Flow", "Action", "Entity", "Entity ID", "Status", "Run ID"]


def _fmt(value: Any) -> Any:
    if isinstance(value, bool):
        return "YES" if value else "NO"
    if isinstance(value, list):
        return "; ".join(str(v) for v in value)
    return value


def _mask_pii(value: str, keep: int = 3) -> str:
    if not value:
        return ""
    return value[:keep] + "…" + value[-2:] if len(value) > keep + 2 else value


class SheetsProjector:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx

    # ------------------------------------------------------------------ tabs
    def project(self, tabs: list[str] | None = None) -> dict[str, Any]:
        requested = tabs or ["Clients", "Matches", "Pipeline", "Outcomes", "AuditTrail"]
        results: dict[str, Any] = {}
        builder = {
            "Clients": self._clients_rows,
            "Matches": self._matches_rows,
            "Pipeline": self._pipeline_rows,
            "Outcomes": self._outcomes_rows,
            "AuditTrail": self._audit_rows,
        }
        headers = {
            "Clients": CLIENT_HEADERS, "Matches": MATCH_HEADERS,
            "Pipeline": PIPELINE_HEADERS, "Outcomes": OUTCOME_HEADERS,
            "AuditTrail": AUDIT_HEADERS,
        }
        for tab in requested:
            if tab not in builder:
                log.warning("unknown sheet tab %s — skipped", tab)
                continue
            rows = builder[tab]()
            result = self.ctx.sheets.sync_tab(tab, headers[tab], rows)
            self.ctx.audit.record("sheets.sync", entity="sheet", entity_id=tab,
                                  detail={"rows": len(rows), "changed": result.get("changed")})
            results[tab] = {**result, "row_count": len(rows)}
        return results

    # ----------------------------------------------------------------- rows
    def _clients_rows(self) -> list[dict[str, Any]]:
        clients = self.ctx.crm.list_clients()
        matches = self.ctx.crm.list_matches()
        by_client: dict[str, list[Match]] = {}
        for m in matches:
            by_client.setdefault(m.client_id, []).append(m)
        redact = bool(self.ctx.cfg.get("privacy.redact_in_sheets"))
        rows = []
        for c in clients:
            ms = by_client.get(c.client_id, [])
            rows.append({
                "Client Code": c.client_code,
                "Full Name": c.full_name,
                "Email": c.email,
                "Phone": _mask_pii(c.phone) if redact else c.phone,
                "Location": c.location,
                "Availability": c.availability,
                "Skills": "; ".join(c.skills),
                "Certifications": "; ".join(c.certifications),
                "Languages": "; ".join(c.languages),
                "Preferred Job Types": "; ".join(c.preferred_job_types),
                "Salary Expectation": c.salary_expectation or "",
                "Commute Limit (min)": c.max_commute_minutes or "",
                "Transport": "; ".join(c.transport),
                "Consent Status": "CONSENTED" if c.consent_share_cv else "NOT CONSENTED",
                "Consent Date": (c.consent_at or "")[:10],
                "Pipeline Stage": c.pipeline_stage,
                "CV Version": c.cv_version,
                "CV Generated At": c.cv_generated_at,
                "Created At": c.created_at,
                "Updated At": c.updated_at,
                "Client ID": c.client_id,
                "Match Count": len(ms),
                "Top Match Score": max((m.score for m in ms), default=""),
            })
        return rows

    def _matches_rows(self) -> list[dict[str, Any]]:
        rows = []
        for m in self.ctx.crm.list_matches():
            rows.append({
                "Match ID": m.match_id, "Client Code": m.client_code,
                "Client Name": m.client_name, "Job Title": m.job_title,
                "Employer": m.employer_name, "Location": m.location,
                "Score": m.score, "Band": m.band,
                "One Cert Away": _fmt(m.certification_away),
                "Reasons": " | ".join(m.reasons[:6]),
                "Gaps": " | ".join(m.gaps[:6]),
                "Status": m.status, "Job URL": m.job_url,
                "Scored At": m.scored_at, "Run ID": m.run_id,
            })
        return rows

    def _pipeline_rows(self) -> list[dict[str, Any]]:
        rows = []
        for c in self.ctx.crm.list_clients():
            matches = self.ctx.crm.list_matches(c.client_id)
            outreach = [o for o in self.ctx.crm.list_outreach()
                        if o.client_id == c.client_id]
            interviews = self.ctx.crm.list_interviews(c.client_id)
            approved = sum(1 for m in matches if m.status in {"approved", "shared"})
            sent = sum(1 for o in outreach if o.status == "sent")
            next_action = self._next_action(c, matches, outreach, interviews)
            rows.append({
                "Client Code": c.client_code, "Full Name": c.full_name,
                "Pipeline Stage": c.pipeline_stage, "Matches": len(matches),
                "Approved": approved, "Outreach Sent": sent,
                "Interviews": len(interviews), "Next Action": next_action,
                "Updated At": c.updated_at,
            })
        return rows

    @staticmethod
    def _next_action(client: Client, matches: list[Match], outreach: list[Any],
                     interviews: list[Any]) -> str:
        if not client.consent_share_cv:
            return "Confirm consent before sharing CV"
        if not client.cv_document_id:
            return "Generate CV"
        if not matches:
            return "Run job search"
        if not any(m.status in {"approved", "shared"} for m in matches):
            return "Specialist: approve or decline matches"
        if not outreach:
            return "Send outreach"
        if not interviews:
            return "Chase employer for interview"
        return "Run follow-up check-in"

    def _outcomes_rows(self) -> list[dict[str, Any]]:
        rows = []
        for f in self.ctx.crm.list_followups():
            client = self.ctx.crm.get_client(f.client_id)
            job = self.ctx.crm.get_job(f.job_id) if f.job_id else None
            rows.append({
                "Client Code": client.client_code if client else f.client_id,
                "Full Name": client.full_name if client else "",
                "Job Title": job.title if job else "",
                "Employer": job.employer_name if job else "",
                "Stage": f.kind,
                "Marker": f"day {f.days_marker}" if f.days_marker else "",
                "Due Date": f.due_at,
                "Status": f.status,
                "Outcome": f.outcome,
                "Logged At": f.created_at,
            })
        return rows

    def _audit_rows(self, limit: int = 300) -> list[dict[str, Any]]:
        entries = self.ctx.audit.entries()[-limit:]
        return [{
            "Timestamp": e.get("ts"), "Flow": e.get("flow"), "Action": e.get("action"),
            "Entity": e.get("entity"), "Entity ID": e.get("entity_id"),
            "Status": e.get("status"), "Run ID": e.get("run_id"),
        } for e in entries]

    # -------------------------------------------------------------- reports
    def outcome_report(self) -> dict[str, Any]:
        """Aggregate numbers for the specialist's weekly report."""
        clients = self.ctx.crm.list_clients()
        matches = self.ctx.crm.list_matches()
        interviews = self.ctx.crm.list_interviews()
        followups = self.ctx.crm.list_followups()
        stages: dict[str, int] = {}
        for c in clients:
            stages[c.pipeline_stage] = stages.get(c.pipeline_stage, 0) + 1
        placed = sum(1 for c in clients if c.pipeline_stage == "placed")
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "clients": len(clients),
            "consented": sum(1 for c in clients if c.consent_share_cv),
            "cvs_generated": sum(1 for c in clients if c.cv_document_id),
            "matches": len(matches),
            "matches_1_cert_away": sum(1 for m in matches if m.certification_away),
            "approved_matches": sum(1 for m in matches if m.status in {"approved", "shared"}),
            "interviews": len(interviews),
            "followups_pending": sum(1 for f in followups if f.status == "pending"),
            "placements": placed,
            "stages": stages,
            "avg_top_score": round(
                sum(max([m.score for m in matches if m.client_id == c.client_id], default=0)
                    for c in clients) / max(1, len(clients)), 1),
        }
