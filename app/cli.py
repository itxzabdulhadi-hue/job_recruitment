"""Job Placement Assistant — command line.

Every capability of the system is reachable here, which is also how the test
plan and the n8n workflow drive it.

  python -m app.cli init                     # create sheets tabs / verify wiring
  python -m app.cli intake --fixture sample  # Flow A .. C from a form submission
  python -m app.cli cv --client JP-AD-0001   # Flow B
  python -m app.cli match --client JP-AD-0001 --daily
  python -m app.cli approve --match m_xxxx  # Flow D
  python -m app.cli interview --match m_xxxx --at "2026-12-02 10:00"
  python -m app.cli complete-interview --interview iv_xxx --outcome yes
  python -m app.cli daily                    # scheduled sweep (C + F + sheets)
  python -m app.cli smoke                    # the full end-to-end demo
  python -m app.cli verify                   # audit chain + duplicate checks
  python -m app.cli serve                    # specialist dashboard
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from app.core.audit import configure_logging, iso
from app.core.config import REPO_ROOT, ConfigError, load
from app.core.context import AppContext, build_context
from app.flows.orchestrator import Orchestrator

FIXTURES = REPO_ROOT / "tests" / "fixtures"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _print(payload: Any, *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
        return
    print(json.dumps(payload, indent=2, default=str))


def _ctx(args: argparse.Namespace) -> AppContext:
    cfg = load()
    data_dir = Path(args.data_dir) if getattr(args, "data_dir", None) else None
    if data_dir is not None:
        data_dir.mkdir(parents=True, exist_ok=True)
    return build_context(
        cfg,
        offline=not getattr(args, "live", False),
        data_dir=data_dir,
        audit_path=(data_dir / "audit.jsonl") if data_dir else None,
        db_path=(data_dir / "state.sqlite3") if data_dir else None,
    )


def _orchestrator(args: argparse.Namespace) -> Orchestrator:
    return Orchestrator(_ctx(args))


def _client_by_ref(orch: Orchestrator, ref: str):
    for c in orch.ctx.crm.list_clients():
        if ref.lower() in {c.client_id.lower(), c.client_code.lower(),
                           c.email.lower(), c.full_name.lower()}:
            return c
    return None


def _load_fixture(name: str) -> dict[str, Any]:
    path = Path(name)
    if not path.exists():
        path = FIXTURES / (name if name.endswith(".json") else f"{name}.json")
    if not path.exists():
        raise SystemExit(f"fixture not found: {name} (looked in {FIXTURES})")
    return json.loads(path.read_text())


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_init(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    result = orch.sheets.project()
    report = orch.sheets.outcome_report()
    _print({"mode": orch.ctx.mode, "sheets": result, "report": report,
            "credentials_required": [
                "AIRTABLE_API_KEY + AIRTABLE_BASE_ID (or HUBSPOT_TOKEN)",
                "GOOGLE_SERVICE_ACCOUNT_JSON (or GOOGLE_OAUTH_* trio)",
                "SYNC_SPREADSHEET_ID", "INTAKE_FORM_ID (optional)",
                "ADZUNA_APP_ID + ADZUNA_APP_KEY", "JOOBLE_API_KEY",
            ]})
    return 0


def cmd_intake(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    payload = _load_fixture(args.fixture)
    if args.email:
        payload["email"] = args.email
    if args.name:
        payload["full_name"] = args.name
    result = orch.on_form_submission(payload)
    _print(result)
    return 0 if result.get("status") in {"ok", "duplicate"} else 1


def cmd_cv(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    client = _client_by_ref(orch, args.client)
    if not client:
        raise SystemExit(f"no client matching {args.client!r}")
    _print(orch.cv.run({"client_id": client.client_id, "reason": "manual"},
                       force=args.force).as_dict())
    return 0


def cmd_match(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    if args.daily:
        _print(orch.matching.run({"reason": "scheduled", "as_of": iso()[:10]}).as_dict())
        return 0
    client = _client_by_ref(orch, args.client)
    if not client:
        raise SystemExit(f"no client matching {args.client!r}")
    _print(orch.matching.run({"client_id": client.client_id,
                              "reason": "manual", "run_key": uuid.uuid4().hex[:8]}).as_dict())
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    _print(orch.approve_match(args.match, note=args.note or "",
                              employer_email=args.employer_email or ""))
    return 0


def cmd_decline(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    _print(orch.decline_match(args.match, note=args.note or ""))
    return 0


def cmd_interview(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    _print(orch.request_interview(args.match, starts_at=args.at or "",
                                  employer_email=args.employer_email or ""))
    return 0


def cmd_complete_interview(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    _print(orch.complete_interview(args.interview, outcome=args.outcome))
    return 0


def cmd_outcome(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    _print(orch.record_outcome(args.followup, args.outcome, note=args.note or ""))
    return 0


def cmd_daily(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    _print(orch.daily_run(as_of=args.as_of))
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    _print(orch.replay_dead_letters(limit=args.limit))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    data = orch.dashboard()
    if args.brief:
        data = {k: data[k] for k in ("mode", "report", "counters", "audit_chain_ok")}
    _print(data)
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    orch = _orchestrator(args)
    ok, count = orch.ctx.audit.verify_chain()
    entries = orch.ctx.audit.entries()
    if args.tail:
        entries = entries[-args.tail:]
    _print({"chain_valid": ok, "entries": count, "last": entries})
    return 0 if ok else 1


def cmd_verify(args: argparse.Namespace) -> int:
    """Duplicate + integrity checks. Used by the test plan and CI."""
    orch = _orchestrator(args)
    ctx = orch.ctx
    clients = ctx.crm.list_clients()
    key_seen: dict[str, int] = {}
    for c in clients:
        key_seen[c.dedupe_key] = key_seen.get(c.dedupe_key, 0) + 1
    dup_clients = {k: v for k, v in key_seen.items() if v > 1}

    match_keys = [(m.client_id, m.job_id) for m in ctx.crm.list_matches()]
    dup_matches = len(match_keys) - len(set(match_keys))
    outreach_keys = [o.dedupe_key for o in ctx.crm.list_outreach()]
    dup_outreach = len(outreach_keys) - len(set(outreach_keys))
    sheet_rows = ctx.sheets.read_tab("Clients") if hasattr(ctx.sheets, "read_tab") else []
    chain_ok, chain_len = ctx.audit.verify_chain()
    result = {
        "clients": len(clients),
        "duplicate_client_keys": dup_clients,
        "matches": len(match_keys),
        "duplicate_matches": dup_matches,
        "outreach": len(outreach_keys),
        "duplicate_outreach": dup_outreach,
        "sheets_client_rows": len(sheet_rows),
        "sheets_matches_crm": len(sheet_rows) == len(clients),
        "audit_chain_valid": chain_ok,
        "audit_entries": chain_len,
        "state": ctx.state.counts(),
        "passed": (not dup_clients and dup_matches == 0 and dup_outreach == 0
                   and len(sheet_rows) == len(clients) and chain_ok),
    }
    _print(result)
    return 0 if result["passed"] else 1


def cmd_smoke(args: argparse.Namespace) -> int:
    from app.demo import run_smoke
    return run_smoke(data_dir=args.data_dir, verbose=not args.quiet)


def cmd_serve(args: argparse.Namespace) -> int:
    from app.server.web import serve
    return serve(host=args.host, port=args.port, live=args.live, data_dir=args.data_dir)


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="job-placement-assistant",
                                description="Job Placement Assistant — orchestrated placement ops")
    p.add_argument("--data-dir", help="runtime directory (default: config app.data_dir)")
    p.add_argument("--live", action="store_true", help="use real credentials (default: offline demo)")
    p.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "WARNING"))
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="verify wiring and create sheet tabs")

    s = sub.add_parser("intake", help="Flow A: process a form submission")
    s.add_argument("--fixture", default="form_submission", help="fixture name or path")
    s.add_argument("--email", help="override the email (to simulate a new person)")
    s.add_argument("--name", help="override the full name")

    s = sub.add_parser("cv", help="Flow B: generate a CV")
    s.add_argument("--client", required=True, help="client id, code, email or name")
    s.add_argument("--force", action="store_true")

    s = sub.add_parser("match", help="Flow C: job search & matching")
    s.add_argument("--client", help="client id/code/email/name")
    s.add_argument("--daily", action="store_true", help="run for every active client")

    s = sub.add_parser("approve", help="Flow D: approve a match (human decision)")
    s.add_argument("--match", required=True)
    s.add_argument("--note", default="")
    s.add_argument("--employer-email", default="")

    s = sub.add_parser("decline", help="decline a recommended match")
    s.add_argument("--match", required=True)
    s.add_argument("--note", default="")

    s = sub.add_parser("interview", help="Flow E: schedule an interview")
    s.add_argument("--match", required=True)
    s.add_argument("--at", help="ISO/local datetime, e.g. '2026-12-02 10:00'")
    s.add_argument("--employer-email", default="")

    s = sub.add_parser("complete-interview", help="mark an interview done + start follow-ups")
    s.add_argument("--interview", required=True)
    s.add_argument("--outcome", default="yes")

    s = sub.add_parser("outcome", help="record a follow-up outcome")
    s.add_argument("--followup", required=True)
    s.add_argument("--outcome", required=True)
    s.add_argument("--note", default="")

    s = sub.add_parser("daily", help="scheduled: matching + follow-ups + sheets")
    s.add_argument("--as-of", dest="as_of", default=None)

    s = sub.add_parser("replay", help="retry dead-lettered payloads")
    s.add_argument("--limit", type=int, default=25)

    s = sub.add_parser("status", help="dashboard JSON")
    s.add_argument("--brief", action="store_true")

    s = sub.add_parser("audit", help="verify + dump the audit trail")
    s.add_argument("--tail", type=int, default=10)

    sub.add_parser("verify", help="duplicate/integrity checks")
    s = sub.add_parser("smoke", help="run the full end-to-end demo")
    s.add_argument("--quiet", action="store_true")

    s = sub.add_parser("serve", help="specialist dashboard + webhook")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    return p


COMMANDS = {
    "init": cmd_init, "intake": cmd_intake, "cv": cmd_cv, "match": cmd_match,
    "approve": cmd_approve, "decline": cmd_decline, "interview": cmd_interview,
    "complete-interview": cmd_complete_interview, "outcome": cmd_outcome,
    "daily": cmd_daily, "replay": cmd_replay, "status": cmd_status,
    "audit": cmd_audit, "verify": cmd_verify, "smoke": cmd_smoke, "serve": cmd_serve,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(args.log_level)
    try:
        return COMMANDS[args.command](args)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
