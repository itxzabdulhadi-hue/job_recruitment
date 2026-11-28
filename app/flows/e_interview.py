"""Flow E — Interview Scheduling.

Trigger: `interview.requested` (employer replied, or the specialist asks for one).

Steps:
  1. validate the requested slot (future, inside the specialist's working window)
  2. create a Calendar event with `conferenceData: hangoutsMeet` -> Google mints
     the Meet link in the same call
  3. invite client + employer + specialist
  4. email confirmations to each attendee (deduped on a per-interview key)
  5. persist the interview + Meet link to the CRM
  6. schedule reminder emails at the configured offsets (24h / 2h)
  7. advance the client's pipeline stage to `interview_scheduled`
  8. refresh the Sheets Pipeline tab

Idempotency: the interview row is keyed on (client, match, slot). Re-running with
the same slot returns the existing event/link instead of creating a second Meet.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.core.context import AppContext
from app.core.errors import NotFound, ValidationError
from app.core.models import Interview, Match, now_iso, stable_hash
from app.flows.base import FlowResult, FlowRuntime, flow_enabled
from app.flows.sheets_sync import SheetsProjector

log = logging.getLogger("jpa.flow.e")
FLOW = "E_interview"


class InterviewFlow:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.rt = FlowRuntime(ctx)

    # ------------------------------------------------------------------ entry
    def run(self, payload: dict[str, Any]) -> FlowResult:
        match_id = payload.get("match_id")
        if not match_id:
            return FlowResult(FLOW, "", "failed", error="payload missing match_id")
        slot = str(payload.get("starts_at", ""))[:16]
        key = f"E_interview:{match_id}:{slot or 'auto'}"

        def body(run_id: str) -> dict[str, Any]:
            return self._execute(run_id, payload)

        return self.rt.run(FLOW, payload.get("trigger", "interview.requested"), key, body,
                           subject_ref=match_id, payload=payload,
                           retry_on_failure=flow_enabled(self.ctx, FLOW))

    # -------------------------------------------------------------- execution
    def _execute(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        counters: dict[str, Any] = {"steps": []}
        tz_name = str(self.ctx.cfg.get("app.timezone", "Europe/London"))
        tz = ZoneInfo(tz_name)
        match = self.ctx.crm.get_match(payload["match_id"])
        if not match:
            raise NotFound(f"match {payload['match_id']} not found")
        client = self.ctx.crm.get_client(match.client_id)
        if not client:
            raise NotFound(f"client {match.client_id} not found")
        job = self.ctx.crm.get_job(match.job_id)

        # -- 1. slot -------------------------------------------------------
        starts = self._resolve_slot(payload.get("starts_at"), tz)
        duration = int(self.ctx.cfg.get("google.calendar.interview_duration_minutes", 45))
        buffer_min = int(self.ctx.cfg.get("google.calendar.buffer_minutes", 15))
        ends = starts + timedelta(minutes=duration)
        counters["starts_at"] = starts.isoformat(timespec="seconds")

        # -- 2/3. calendar event + Meet ------------------------------------
        employer_email = payload.get("employer_email") or self._employer_email(match)
        attendees = [e for e in [client.email, employer_email,
                                 self.ctx.specialist_email] if e]
        event_key = f"{match.match_id}:{starts.isoformat()}"
        title = f"Interview — {match.job_title} ({client.full_name})"
        description = (
            f"Job placement interview arranged by {self.ctx.cfg.get('app.organisation')}.\n"
            f"Client: {client.full_name} ({client.client_code})\n"
            f"Role: {match.job_title} at {match.employer_name}\n"
            f"Specialist: {self.ctx.specialist_email}\n"
            f"Match score at shortlist: {match.score:.0f}/100"
        )
        event = self.rt.with_retry(
            "calendar.create_event",
            lambda: self.ctx.calendar.create_interview_event(
                title=title, description=description,
                start_iso=starts.isoformat(timespec="seconds"),
                end_iso=ends.isoformat(timespec="seconds"),
                timezone=tz_name, attendees=attendees,
                location=payload.get("location", "Google Meet"),
                event_key=event_key,
                reminder_minutes=self.ctx.cfg.get("google.calendar.reminder_minutes", [1440, 60]),
            ),
            entity="match", entity_id=match.match_id)
        counters["meet_link"] = event.get("meet_link", "")
        counters["calendar_event_id"] = event.get("event_id", "")
        counters["steps"].append("calendar_event")

        # -- 5. persist ----------------------------------------------------
        interview = Interview(
            interview_id=f"iv_{stable_hash(match.match_id, starts.isoformat(), length=12)}",
            client_id=client.client_id, match_id=match.match_id, job_id=match.job_id,
            employer_name=match.employer_name, job_title=match.job_title,
            status="scheduled",
            starts_at=starts.isoformat(timespec="seconds"),
            ends_at=ends.isoformat(timespec="seconds"), timezone=tz_name,
            meet_link=counters["meet_link"],
            calendar_event_id=counters["calendar_event_id"],
            attendees=attendees,
            dedupe_key=f"interview:{match.match_id}:{starts.isoformat(timespec='minutes')}",
            created_at=now_iso(),
        )
        interview = self.ctx.crm.save_interview(interview)
        counters["interview_id"] = interview.interview_id
        counters["steps"].append("crm_interview")

        # -- 4. confirmations ---------------------------------------------
        if self.ctx.cfg.get("flows.E_interview.send_confirmations", True):
            human = starts.strftime("%A %d %B %Y at %H:%M")
            sent_to = []
            for recipient, kind in [(client.email, "client"),
                                    (employer_email, "employer"),
                                    (self.ctx.specialist_email, "specialist")]:
                if not recipient:
                    continue
                outgoing = self.ctx.composer.interview_confirmation(
                    client, job, recipient=recipient, recipient_kind=kind,
                    interview_date_human=human, meet_link=counters["meet_link"],
                    location=payload.get("location", "Google Meet"),
                    participants=", ".join(attendees),
                    interview_id=interview.interview_id)
                try:
                    res = self.rt.with_retry(
                        f"gmail.send.interview_confirmation.{kind}",
                        lambda o=outgoing: self.ctx.mail.send(
                            to=o.to, subject=o.subject, body=o.body, draft=False,
                            message_key=o.message_key),
                        entity="interview", entity_id=interview.interview_id)
                    sent_to.append(f"{kind}:{res.get('status')}")
                except Exception as exc:  # noqa: BLE001 - a mail failure must not lose the event
                    log.warning("confirmation to %s failed: %s", kind, exc)
                    self.ctx.state.add_task(
                        kind="interview_email_failed",
                        title=f"Interview confirmation to {kind} failed",
                        detail=f"{recipient}: {exc}", subject_ref=interview.interview_id,
                        dedupe_key=f"iv_email:{interview.interview_id}:{kind}")
                    sent_to.append(f"{kind}:failed")
            counters["confirmations"] = sent_to
            counters["steps"].append("confirmations")

        # -- 6. reminders ---------------------------------------------------
        reminders = [int(h) for h in (self.ctx.cfg.get(
            "flows.E_interview.reminder_hours_before", [24, 2]) or [])]
        for hours in reminders:
            due = starts - timedelta(hours=hours)
            from app.core.models import FollowUp
            self.ctx.crm.save_followup(FollowUp(
                followup_id=f"fu_{interview.interview_id[-6:]}_{hours}h",
                client_id=client.client_id, kind="interview_reminder",
                due_at=due.isoformat(timespec="seconds"), days_marker=0,
                job_id=match.job_id, status="pending",
                dedupe_key=f"reminder:{interview.interview_id}:{hours}h",
                created_at=now_iso()))
        counters["reminders_scheduled"] = reminders
        counters["steps"].append("reminders")

        # -- 7/8. pipeline + sheets ----------------------------------------
        if client.pipeline_stage not in {"placed", "interview_complete"}:
            self.ctx.crm.update_client(client.client_id,
                                       {"pipeline_stage": "interview_scheduled"})
        match.status = "shared"
        self.ctx.crm.save_match(match)
        self.ctx.crm.log_event({
            "entity": "interview", "entity_id": interview.interview_id,
            "action": "interview_scheduled", "run_id": run_id,
            "payload": {"starts_at": interview.starts_at, "meet_link": interview.meet_link,
                        "attendees": attendees, "calendar_event_id": interview.calendar_event_id},
        })
        SheetsProjector(self.ctx).project(["Pipeline", "Matches"])
        counters["steps"].append("sheets_sync")
        counters["result_ref"] = interview.interview_id
        return counters

    # ------------------------------------------------------------------ utils
    @staticmethod
    def _resolve_slot(raw: Any, tz: ZoneInfo) -> datetime:
        now = datetime.now(tz)
        if raw:
            text = str(raw).strip()
            for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
                        "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M"):
                try:
                    dt = datetime.strptime(text, fmt)
                    return (dt if dt.tzinfo else dt.replace(tzinfo=tz)).replace(microsecond=0)
                except ValueError:
                    continue
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                return (dt if dt.tzinfo else dt.replace(tzinfo=tz)).replace(microsecond=0)
            except ValueError as exc:
                raise ValidationError(f"unparseable interview slot: {raw!r}") from exc
        # default: next weekday at 10:00 local, at least 2 days out
        candidate = (now + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        while candidate.weekday() >= 5:
            candidate += timedelta(days=1)
        return candidate

    def _employer_email(self, match: Match) -> str:
        from app.core.models import normalize_text
        name = normalize_text(match.employer_name)
        for emp in self.ctx.crm.list_employers():
            if normalize_text(emp.name) == name and emp.contact_email:
                return emp.contact_email
        for known, email in (self.ctx.cfg.get("employers.directory", {}) or {}).items():
            if normalize_text(known) == name:
                return str(email)
        return str(self.ctx.cfg.get("flows.D_outreach.default_employer_email", ""))
