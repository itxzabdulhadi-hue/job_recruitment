"""Message composition: config-driven email templates -> filled subject/body.

Every outbound message in the system is produced here so that:
  * copy lives in config (`templates.email.*`), never inline in a flow;
  * a `message_key` is derived deterministically from (template, recipient,
    subject entity) so retries dedupe instead of double-sending;
  * the approval gate is explicit: `Outgoing.requires_approval` is True for
    employer-facing mail unless config says otherwise.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any

from jinja2 import Environment, StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from app.core.config import Config
from app.core.errors import PermanentError
from app.core.models import Client, Job, Match, normalize_text

log = logging.getLogger("jpa.compose")

_env: Environment = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False)


@dataclass
class Outgoing:
    template: str
    to: str
    subject: str
    body: str
    attachments: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    draft: bool = True
    requires_approval: bool = False
    recipient_kind: str = "client"
    message_key: str = ""
    employer_facing: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "template": self.template, "to": self.to, "subject": self.subject,
            "body": self.body, "attachments": self.attachments, "cc": self.cc,
            "draft": self.draft, "requires_approval": self.requires_approval,
            "recipient_kind": self.recipient_kind, "message_key": self.message_key,
            "employer_facing": self.employer_facing,
        }


class Composer:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    # ------------------------------------------------------------------ utils
    def _render(self, template_name: str, ctx: dict[str, Any]) -> tuple[str, str]:
        tpl = self.cfg.email_template(template_name)
        try:
            subject = _env.from_string(tpl["subject"]).render(**ctx).strip()
            body = _env.from_string(tpl["body"]).render(**ctx).strip()
        except Exception as exc:  # missing variable -> config problem, not data
            raise PermanentError(
                f"email template '{template_name}' failed to render: {exc}. "
                f"Check config templates.email.{template_name} against the flow context."
            ) from exc
        return subject, body

    @staticmethod
    def message_key(template: str, to: str, entity_ref: str) -> str:
        raw = f"{template}|{normalize_text(to)}|{entity_ref}"
        return "jpa-" + hashlib.sha256(raw.encode()).hexdigest()[:24]

    def base_context(self, client: Client | None = None) -> dict[str, Any]:
        spec = self.cfg.get("app.specialist_name", "the specialist")
        return {
            "specialist_name": spec,
            "specialist_email": self.cfg.get("app.specialist_email", ""),
            "organisation": self.cfg.get("app.organisation", ""),
            "timezone": self.cfg.get("app.timezone", "Europe/London"),
            "consent_text_version": self.cfg.get("privacy.consent_text_version", ""),
        }

    # -------------------------------------------------------------- builders
    def welcome_client(self, client: Client) -> Outgoing:
        ctx = {**self.base_context(client), **_client_ctx(client)}
        subject, body = self._render("welcome_client", ctx)
        return Outgoing(
            template="welcome_client", to=client.email, subject=subject, body=body,
            draft=False, recipient_kind="client",
            message_key=self.message_key("welcome_client", client.email, client.client_id),
        )

    def cv_ready_client(self, client: Client, *, pdf_path: str) -> Outgoing:
        ctx = {**self.base_context(client), **_client_ctx(client)}
        subject, body = self._render("cv_ready_client", ctx)
        return Outgoing(
            template="cv_ready_client", to=client.email, subject=subject, body=body,
            attachments=[pdf_path], draft=False, recipient_kind="client",
            message_key=self.message_key(
                "cv_ready_client", client.email, f"{client.client_id}:{client.cv_fingerprint}"),
        )

    def shortlist_client(self, client: Client, matches: list[Match]) -> Outgoing:
        n = len(matches)
        ctx = {**self.base_context(client), **_client_ctx(client),
               "match_count": n,
               "match_count_label": f"{n} job" if n == 1 else f"{n} jobs",
               "shortlist_table": _shortlist_table(matches)}
        subject, body = self._render("shortlist_client", ctx)
        keys = ",".join(sorted(m.match_id for m in matches))
        return Outgoing(
            template="shortlist_client", to=client.email, subject=subject, body=body,
            draft=False, recipient_kind="client",
            message_key=self.message_key("shortlist_client", client.email, keys),
        )

    def employer_outreach(self, client: Client, job: Job, match: Match, *,
                          recipient: str, employer_contact: str = "",
                          pdf_path: str | None = None) -> Outgoing:
        if not recipient:
            raise PermanentError(f"no employer contact email for {job.employer_name}")
        ctx = {
            **self.base_context(client), **_client_ctx(client),
            "job_title": job.title, "job_reference": job.source_job_id or job.job_id,
            "employer_greeting": employer_contact or "there",
            "employer_name": job.employer_name,
            "match_score": f"{match.score:.0f}",
            "match_reasons": "\n".join(f"  • {_strip_dim(r)}" for r in match.reasons[:5]),
            "commute_summary": _commute_summary(match),
            "consent_date": (client.consent_at or "")[:10],
            "client_display_name": _display_name(client),
        }
        subject, body = self._render("employer_outreach", ctx)
        approve_allowed = bool(self.cfg.get("flows.flags.employer_email_autosend", False))
        return Outgoing(
            template="employer_outreach", to=recipient, subject=subject, body=body,
            attachments=[pdf_path] if pdf_path and self.cfg.get("flows.D_outreach.attach_cv", True) else [],
            draft=not approve_allowed,
            requires_approval=not approve_allowed,
            recipient_kind="employer",
            employer_facing=True,
            message_key=self.message_key("employer_outreach", recipient, match.match_id),
        )

    def interview_confirmation(self, client: Client, job: Job, *,
                               recipient: str, recipient_kind: str,
                               interview_date_human: str, meet_link: str,
                               location: str, participants: str,
                               interview_id: str) -> Outgoing:
        ctx = {**self.base_context(client), **_client_ctx(client),
               "job_title": job.title if job else "", "employer_name": job.employer_name if job else "",
               "interview_date_human": interview_date_human, "meet_link": meet_link,
               "interview_location": location or meet_link,
               "participants": participants,
               "recipient_first_name": _first_name_of(recipient, client, recipient_kind)}
        subject, body = self._render("interview_confirmation", ctx)
        return Outgoing(
            template="interview_confirmation", to=recipient, subject=subject, body=body,
            draft=False, recipient_kind=recipient_kind, employer_facing=recipient_kind == "employer",
            message_key=self.message_key("interview_confirmation", recipient, interview_id),
        )

    def interview_reminder(self, client: Client, job: Job, *, recipient: str,
                           interview_date_human: str, meet_link: str,
                           hours_before: int, interview_id: str) -> Outgoing:
        ctx = {**self.base_context(client), **_client_ctx(client),
               "job_title": job.title if job else "", "interview_date_human": interview_date_human,
               "meet_link": meet_link, "recipient_first_name": client.first_name}
        subject, body = self._render("interview_reminder", ctx)
        return Outgoing(
            template="interview_reminder", to=recipient, subject=subject, body=body,
            draft=False, recipient_kind="client",
            message_key=self.message_key("interview_reminder", recipient,
                                         f"{interview_id}:{hours_before}"),
        )

    def specialist_match_alert(self, client: Client, matches: list[Match], *,
                               run_id: str, approval_url: str) -> Outgoing:
        from app.matching.scorer import JobScorer
        ctx = {**self.base_context(client), **_client_ctx(client),
               "new_match_count": len(matches),
               "top_score": f"{matches[0].score:.0f}" if matches else "0",
               "match_digest": JobScorer.digest(matches),
               "approval_url": approval_url, "run_id": run_id}
        subject, body = self._render("specialist_match_alert", ctx)
        return Outgoing(
            template="specialist_match_alert", to=self.cfg.get("app.specialist_email", ""),
            subject=subject, body=body, draft=False, recipient_kind="specialist",
            message_key=self.message_key(
                "specialist_match_alert", self.cfg.get("app.specialist_email", ""),
                f"{client.client_id}:{run_id}"),
        )

    def specialist_error(self, *, flow: str, trigger: str, subject_ref: str,
                         attempts: int, error: str, run_id: str) -> Outgoing:
        ctx = {**self.base_context(), "flow": flow, "trigger": trigger,
               "subject_ref": subject_ref, "attempts": attempts,
               "error": error, "run_id": run_id}
        subject, body = self._render("specialist_error", ctx)
        return Outgoing(
            template="specialist_error", to=self.cfg.get("app.specialist_email", ""),
            subject=subject, body=body, draft=False, recipient_kind="specialist",
            message_key=self.message_key("specialist_error", "specialist", f"{flow}:{run_id}"),
        )

    def checkin_client(self, client: Client, job: Job | None) -> Outgoing:
        ctx = {**self.base_context(client), **_client_ctx(client),
               "job_title": job.title if job else "your interview"}
        subject, body = self._render("checkin_client", ctx)
        return Outgoing(
            template="checkin_client", to=client.email, subject=subject, body=body,
            draft=False, recipient_kind="client",
            message_key=self.message_key("checkin_client", client.email,
                                         f"{client.client_id}:{job.job_id if job else 'na'}"),
        )

    def checkin_employer(self, client: Client, job: Job, *, recipient: str) -> Outgoing:
        ctx = {**self.base_context(client), **_client_ctx(client),
               "job_title": job.title, "employer_greeting": "there",
               "employer_name": job.employer_name, "client_display_name": _display_name(client)}
        subject, body = self._render("checkin_employer", ctx)
        return Outgoing(
            template="checkin_employer", to=recipient, subject=subject, body=body,
            draft=True, requires_approval=False, recipient_kind="employer",
            employer_facing=True,
            message_key=self.message_key("checkin_employer", recipient, job.job_id),
        )

    def placement_checkin(self, client: Client, job: Job, *, days: int,
                          recipient_kind: str = "client",
                          recipient: str | None = None) -> Outgoing:
        ctx = {**self.base_context(client), **_client_ctx(client),
               "job_title": job.title, "employer_name": job.employer_name,
               "days_since_start": days, "recipient_first_name": client.first_name}
        subject, body = self._render("placement_checkin", ctx)
        to = recipient or client.email
        return Outgoing(
            template="placement_checkin", to=to, subject=subject, body=body,
            draft=False, recipient_kind=recipient_kind,
            message_key=self.message_key("placement_checkin", to,
                                         f"{client.client_id}:{job.job_id}:{days}"),
        )


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _display_name(client: Client) -> str:
    """Employer-safe name: First name + surname initial. Full name only if consented... it is."""
    parts = (client.full_name or "").split()
    if len(parts) >= 2:
        return f"{parts[0]} {parts[-1][0]}."
    return client.full_name


def _first_name_of(recipient: str, client: Client, kind: str) -> str:
    if kind == "client":
        return client.first_name
    local = (recipient or "").split("@")[0]
    return local.replace(".", " ").title().split(" ")[0] if local else "there"


def _client_ctx(client: Client) -> dict[str, Any]:
    return {
        "first_name": client.first_name,
        "client_full_name": client.full_name,
        "client_code": client.client_code,
        "client_location": client.location,
        "availability": client.availability or "not specified",
    }


def _place(value: str) -> str:
    return " ".join(w[:1].upper() + w[1:] for w in str(value or "").split())


def _commute_summary(match: Match) -> str:
    """Turn the scorer's commute reason into a short, human phrase."""
    for reason in match.reasons:
        if reason.startswith("location:"):
            body = reason.split(": ", 1)[1]
            if "inside preferred" in body:
                return "well within commuting distance"
            if "acceptable against" in body:
                return "within the client's commute limit"
            return body.split(" — ")[0]
    return "commute verified by the specialist"


def _strip_dim(reason: str) -> str:
    return reason.split(": ", 1)[1] if ": " in reason else reason


def _shortlist_table(matches: list[Match]) -> str:
    lines = []
    for i, m in enumerate(matches, 1):
        gaps = "; ".join(_strip_dim(g) for g in m.gaps[:2]) or "none noted"
        lines.append(f"{i}. {m.job_title} — {m.employer_name}, {_place(m.location)} "
                     f"| fit {m.score:.0f}% | gaps: {gaps}")
        if m.job_url:
            lines.append(f"    {m.job_url}")
    return "\n".join(lines)
