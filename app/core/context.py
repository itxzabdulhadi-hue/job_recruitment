"""Wiring: builds the full dependency graph once, from config.

`AppContext` is what every flow receives. Swapping demo -> live is a config/env
change here and nowhere else. Flows never import a concrete connector.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.connectors.base import (
    CalendarConnector, CRMConnector, FormConnector, JobSource, MailConnector, SheetsConnector,
)
from app.connectors.calendar import GoogleCalendar, LocalCalendar
from app.connectors.crm_sqlite import SqliteCRM
from app.connectors.forms import GoogleFormNormalizer
from app.connectors.jobs import AdzunaSource, DemoJobSource, JoobleSource
from app.connectors.mail import Gmail, LocalMail
from app.connectors.sheets import GoogleSheets, LocalSheets
from app.core.audit import AuditLog, audit, configure_logging
from app.core.compose import Composer
from app.core.config import REPO_ROOT, Config, ConfigError, load
from app.core.errors import PermanentError, RetryPolicy
from app.core.state import StateStore
from app.matching.scorer import JobScorer, MatchConfig

log = logging.getLogger("jpa.context")


def _google_credentials(cfg: Config) -> Any:
    """Build google-auth credentials from a service account or a refresh token."""
    try:
        from google.oauth2 import service_account  # type: ignore
        from google.oauth2.credentials import Credentials  # type: ignore
        from google.auth.transport.requests import Request  # type: ignore
    except ImportError as exc:  # pragma: no cover - live-mode only dependency
        raise ConfigError(
            "Live Google mode needs: pip install google-api-python-client google-auth "
            "google-auth-httplib2"
        ) from exc

    scopes = cfg.get("google.scopes", [])
    sa_json = cfg.get("google.service_account_json", "")
    if sa_json:
        import json
        info = json.loads(Path(sa_json).read_text() if Path(sa_json).exists() else sa_json)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=scopes, subject=cfg.get("google.delegated_user"))
        creds.refresh(Request())
        return creds
    refresh = cfg.get("google.oauth_refresh_token", "")
    if not refresh:
        raise ConfigError(
            "Live Google mode requires GOOGLE_SERVICE_ACCOUNT_JSON or "
            "GOOGLE_OAUTH_REFRESH_TOKEN. Run scripts/google_oauth.py to mint one."
        )
    creds = Credentials(
        token=None, refresh_token=refresh,
        client_id=cfg.get("google.oauth_client_id"),
        client_secret=cfg.get("google.oauth_client_secret"),
        token_uri="https://oauth2.googleapis.com/token", scopes=scopes,
    )
    creds.refresh(Request())
    return creds


@dataclass
class AppContext:
    cfg: Config
    crm: CRMConnector
    sheets: SheetsConnector
    mail: MailConnector
    calendar: CalendarConnector
    forms: FormConnector
    job_sources: list[JobSource]
    state: StateStore
    audit: AuditLog
    composer: Composer
    scorer: JobScorer
    retry: RetryPolicy
    runtime_dir: Path
    artifacts: dict[str, Any] = field(default_factory=dict)

    # ---- convenience -------------------------------------------------------
    @property
    def specialist_email(self) -> str:
        return str(self.cfg.get("app.specialist_email", ""))

    @property
    def mode(self) -> str:
        return self.cfg.mode

    def flag(self, name: str) -> bool:
        return bool(self.cfg.get(f"flows.flags.{name}", False))

    def path(self, *parts: str) -> Path:
        p = self.runtime_dir.joinpath(*parts)
        if p.suffix:
            p.parent.mkdir(parents=True, exist_ok=True)
        else:
            p.mkdir(parents=True, exist_ok=True)
        return p


def build_context(cfg: Config | None = None, *, offline: bool | None = None,
                  data_dir: str | Path | None = None,
                  audit_path: str | Path | None = None,
                  db_path: str | Path | None = None) -> AppContext:
    """Assemble connectors. `offline=True` forces the credential-free stack."""
    cfg = cfg or load()
    configure_logging()
    is_demo = cfg.is_demo if offline is None else offline
    runtime = Path(data_dir) if data_dir else cfg.data_dir
    runtime = runtime if runtime.is_absolute() else REPO_ROOT / runtime
    runtime.mkdir(parents=True, exist_ok=True)

    state = StateStore(db_path or cfg.get("runtime.database"))
    audit_log = AuditLog(audit_path or cfg.get("runtime.audit_log"))
    retry = RetryPolicy.from_config(cfg.get("runtime.retry", {}))

    # ---- CRM -------------------------------------------------------------
    local_crm = SqliteCRM(runtime / "crm_mirror.sqlite3")
    provider = str(cfg.get("crm.provider", "demo")).lower()
    if is_demo or provider == "demo":
        crm: CRMConnector = local_crm
    elif provider == "airtable":
        from app.connectors.crm_airtable import AirtableCRM
        crm = AirtableCRM(base_id=str(cfg.get("crm.base_id", "")),
                          api_key=str(cfg.get("crm.api_key", "")),
                          tables=dict(cfg.get("crm.tables", {})))
    elif provider == "hubspot":
        from app.connectors.crm_hubspot import HubSpotCRM
        crm = HubSpotCRM(token=str(cfg.get("crm.hubspot_token", "")), mirror=local_crm)
    else:
        raise ConfigError(f"unknown crm.provider {provider!r}")

    # ---- Google stack ----------------------------------------------------
    creds = None if is_demo else _google_credentials(cfg)
    if is_demo:
        sheets: SheetsConnector = LocalSheets(runtime / "sheets")
        mail: MailConnector = LocalMail(runtime / "mail")
        calendar: CalendarConnector = LocalCalendar(runtime / "calendar")
    else:
        sheets = GoogleSheets(spreadsheet_id=str(cfg.get("google.sheets.spreadsheet_id", "")),
                              credentials=creds)
        mail = Gmail(credentials=creds, sender=str(cfg.get("google.gmail.sender", "")))
        calendar = GoogleCalendar(credentials=creds,
                                  calendar_id=str(cfg.get("google.calendar.calendar_id", "primary")))
    mail.sender = getattr(mail, "sender", cfg.get("google.gmail.sender", ""))  # type: ignore[attr-defined]

    # ---- Job sources -----------------------------------------------------
    sources: list[JobSource] = []
    if cfg.get("job_apis.adzuna.enabled"):
        adz = cfg.get("job_apis.adzuna", {})
        if is_demo or not (adz.get("app_id") and adz.get("app_key")):
            log.info("Adzuna disabled (no credentials) — using demo feed")
        else:
            sources.append(AdzunaSource(
                app_id=adz["app_id"], app_key=adz["app_key"], base_url=adz["base_url"],
                country=adz.get("country", "gb"),
                results_per_page=int(adz.get("results_per_page", 50)),
                max_pages=int(adz.get("max_pages", 2))))
    if cfg.get("job_apis.jooble.enabled"):
        jo = cfg.get("job_apis.jooble", {})
        if is_demo or not jo.get("api_key"):
            log.info("Jooble disabled (no credentials)")
        else:
            sources.append(JoobleSource(api_key=jo["api_key"], base_url=jo["base_url"]))
    if not sources:
        sources.append(DemoJobSource(cfg.get("job_apis.demo_feed.fixture")))

    scorer = JobScorer(MatchConfig.from_config(cfg.raw))

    return AppContext(
        cfg=cfg, crm=crm, sheets=sheets, mail=mail, calendar=calendar,
        forms=GoogleFormNormalizer(), job_sources=sources, state=state, audit=audit_log,
        composer=Composer(cfg), scorer=scorer, retry=retry, runtime_dir=runtime,
    )
