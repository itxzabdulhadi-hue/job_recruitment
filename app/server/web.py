"""Specialist console: a zero-dependency HTTP app (stdlib only).

Why stdlib: the agent has to run on a free tier / laptop with nothing but
Python. The same endpoints are what n8n (or a Google Apps Script trigger) calls.

Endpoints
  GET  /                      dashboard (HTML)
  GET  /api/state             full dashboard JSON
  GET  /api/health            liveness + audit-chain status
  POST /hooks/intake          Google Form submission  -> Flow A..C
  POST /api/clients           manual client create    -> Flow A..C
  GET  /approvals/<client>    approval screen (HTML)
  POST /api/matches/<id>/approve   -> Flow D
  POST /api/matches/<id>/decline
  POST /api/interviews             -> Flow E
  POST /api/interviews/<id>/complete -> Flow F
  POST /api/followups/<id>/outcome
  POST /api/daily             scheduler tick (C + F + Sheets)
  POST /api/dlq/replay        retry parked payloads
  GET  /api/audit             audit trail (tail)
  GET  /files/<path>          generated CVs (served read-only)
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from app.core.audit import configure_logging
from app.core.config import REPO_ROOT, load
from app.core.context import build_context
from app.flows.orchestrator import Orchestrator
from app.server import ui

log = logging.getLogger("jpa.server")

MAX_BODY = 2 * 1024 * 1024


def _orchestrator(data_dir: str | Path | None, live: bool) -> Orchestrator:
    cfg = load()
    return Orchestrator(build_context(
        cfg, offline=not live, data_dir=Path(data_dir) if data_dir else None,
        audit_path=(Path(data_dir) / "audit.jsonl") if data_dir else None,
        db_path=(Path(data_dir) / "state.sqlite3") if data_dir else None))


class Handler(BaseHTTPRequestHandler):
    server_version = "JobPlacementAssistant/1.0"
    orch: Orchestrator  # injected

    # ------------------------------------------------------------- plumbing
    def log_message(self, fmt: str, *args: Any) -> None:  # quieter default logging
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, code: int, body: bytes, ctype: str = "application/json",
              extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # allow the preview proxy / iframe embedding
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload: Any, code: int = 200) -> None:
        self._send(code, json.dumps(payload, indent=2, default=str).encode(), "application/json")

    def _html(self, html: str, code: int = 200) -> None:
        self._send(code, html.encode(), "text/html; charset=utf-8")

    def _body(self) -> tuple[dict[str, Any], dict[str, list[str]]]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("payload too large")
        raw = self.rfile.read(length) if length else b""
        ctype = self.headers.get("Content-Type", "")
        if not raw:
            return {}, {}
        if "application/json" in ctype:
            try:
                parsed = json.loads(raw)
                return (parsed if isinstance(parsed, dict) else {"value": parsed}), {}
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON body: {exc}") from exc
        form = parse_qs(raw.decode("utf-8", "ignore"))
        return {k: v[0] if len(v) == 1 else v for k, v in form.items()}, form

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, b"")

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self._html(ui.dashboard_html(self.orch.dashboard()))
            if path == "/api/state":
                return self._json(self.orch.dashboard())
            if path == "/api/health":
                ok, count = self.orch.ctx.audit.verify_chain()
                return self._json({
                    "status": "ok", "mode": self.orch.ctx.mode,
                    "audit_chain_valid": ok, "audit_entries": count,
                    "counters": self.orch.ctx.state.counts()})
            m = re.fullmatch(r"/approvals/([\w\-]+)", path)
            if m:
                client = self.orch.ctx.crm.get_client(m.group(1))
                if not client:
                    return self._html(ui.not_found_page("No such client"), 404)
                return self._html(ui.approvals_html(
                    client, self.orch.approvals_for(client.client_id)))
            if path == "/api/audit":
                entries = self.orch.ctx.audit.entries()[-200:]
                ok, count = self.orch.ctx.audit.verify_chain()
                return self._json({"chain_valid": ok, "entries": count, "tail": entries})
            if path.startswith("/files/"):
                return self._serve_file(path[len("/files/"):])
            if path == "/api/sheets":
                return self._json({tab: self.orch.ctx.sheets.read_tab(tab)
                                   for tab in ("Clients", "Matches", "Pipeline", "Outcomes")
                                   if hasattr(self.orch.ctx.sheets, "read_tab")})
            return self._json({"error": "not found", "path": path}, 404)
        except Exception as exc:  # noqa: BLE001
            log.exception("GET %s failed", path)
            return self._json({"error": str(exc)}, 500)

    def _serve_file(self, rel: str) -> None:
        target = (self.orch.ctx.runtime_dir / rel).resolve()
        root = self.orch.ctx.runtime_dir.resolve()
        if not str(target).startswith(str(root)) or not target.is_file():
            return self._json({"error": "not found"}, 404)
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self._send(200, target.read_bytes(), ctype,
                   {"Content-Disposition": f'inline; filename="{target.name}"'})

    # ----------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            payload, _form = self._body()
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)

        routes: list[tuple[str, Callable[[dict[str, Any]], Any]]] = [
            (r"/hooks/intake", self._intake),
            (r"/api/clients", self._intake),
            (r"/api/matches/(?P<match_id>[\w\-]+)/approve", self._approve),
            (r"/api/matches/(?P<match_id>[\w\-]+)/decline", self._decline),
            (r"/api/interviews", self._interview),
            (r"/api/interviews/(?P<interview_id>[\w\-]+)/complete", self._complete_interview),
            (r"/api/followups/(?P<followup_id>[\w\-]+)/outcome", self._outcome),
            (r"/api/daily", self._daily),
            (r"/api/dlq/replay", self._dlq),
        ]
        for pattern, fn in routes:
            m = re.fullmatch(pattern, path)
            if m:
                try:
                    result = fn({**payload, **m.groupdict()})
                except Exception as exc:  # noqa: BLE001
                    log.exception("POST %s failed", path)
                    return self._json({"error": str(exc)}, 500)
                if isinstance(result, tuple):
                    return self._json(result[0], result[1])
                return self._json(result)
        return self._json({"error": "not found", "path": path}, 404)

    # --------------------------------------------------------------- routes
    _LABEL_HINTS = ("full name", "email", "phone", "location", "postcode", "skills",
                    "certification", "availability", "schedule", "transport",
                    "commute", "job type", "salary", "language", "barrier",
                    "adjustment", "accommodation", "consent", "work history",
                    "experience")

    def _intake(self, payload: dict[str, Any]) -> Any:
        """Accept the three shapes the outside world actually sends:

        1. the Google Forms API webhook body  ({"answers": {questionId: ...}})
        2. n8n / custom JSON with our field keys ({"full_name": "...", ...})
        3. a flat human-shaped object ({"Email address": "...", ...})
        """
        candidate = payload.get("form") or payload.get("answers") or payload
        if isinstance(candidate, dict) and isinstance(candidate.get("answers"), dict) \
                and any(k.startswith("q_") for k in candidate["answers"]):
            candidate = candidate["answers"]
        if isinstance(candidate, dict) and "answers" in candidate \
                and isinstance(candidate["answers"], list):
            candidate = candidate  # legacy list form, handled by the normalizer
        form = candidate if isinstance(candidate, dict) else {}

        # detect a human-labelled object and translate it to canonical keys
        lowered = {str(k).lower() for k in form.keys()}
        looks_labelled = any(any(h in k for h in self._LABEL_HINTS) for k in lowered) \
            and not any(k in form for k in ("full_name", "email", "skills"))
        if looks_labelled:
            form = self._relabel(form)

        if not any(k in form for k in ("answers", "responseId")) and \
                not any(k.startswith("q_") for k in form):
            form = {"responseId": payload.get("responseId") or f"http-{abs(hash(str(form))) % 10**9}",
                    "_meta": {"source": "http"},
                    **form}
        return self.orch.on_form_submission(form)

    @staticmethod
    def _relabel(form: dict[str, Any]) -> dict[str, Any]:
        """Map 'Email address' -> 'email', 'Schedule constraints' -> 'schedule_constraints'."""
        from app.connectors.forms import FORM_SPEC
        spec = {f.label.strip().lower(): f.key for f in FORM_SPEC}
        out: dict[str, Any] = {}
        for key, value in form.items():
            lowered = str(key).strip().lower()
            target = spec.get(lowered)
            if target is None:
                for label, field_key in spec.items():
                    if lowered and (lowered in label or label in lowered):
                        target = field_key
                        break
            out[target or lowered.replace(" ", "_")] = value
        return out

    def _approve(self, payload: dict[str, Any]) -> Any:
        return self.orch.approve_match(
            payload["match_id"],
            actor=payload.get("actor") or self.orch.ctx.specialist_email,
            note=payload.get("note", ""),
            employer_email=payload.get("employer_email", ""))

    def _decline(self, payload: dict[str, Any]) -> Any:
        return self.orch.decline_match(payload["match_id"],
                                       actor=payload.get("actor"),
                                       note=payload.get("note", ""))

    def _interview(self, payload: dict[str, Any]) -> Any:
        return self.orch.request_interview(payload["match_id"],
                                           starts_at=payload.get("starts_at", ""),
                                           employer_email=payload.get("employer_email", ""))

    def _complete_interview(self, payload: dict[str, Any]) -> Any:
        return self.orch.complete_interview(payload["interview_id"],
                                            outcome=payload.get("outcome", "yes"))

    def _outcome(self, payload: dict[str, Any]) -> Any:
        return self.orch.record_outcome(payload["followup_id"],
                                        payload.get("outcome", ""),
                                        note=payload.get("note", ""))

    def _daily(self, payload: dict[str, Any]) -> Any:
        return self.orch.daily_run(as_of=payload.get("as_of"))

    def _dlq(self, payload: dict[str, Any]) -> Any:
        return self.orch.replay_dead_letters(limit=int(payload.get("limit", 25)))


def make_server(host: str = "0.0.0.0", port: int = 8080, *,
                data_dir: str | Path | None = None, live: bool = False
                ) -> ThreadingHTTPServer:
    orch = _orchestrator(data_dir, live)
    handler = type("BoundHandler", (Handler,), {"orch": orch})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def serve(host: str = "0.0.0.0", port: int = 8080, *,
          data_dir: str | Path | None = None, live: bool = False) -> int:
    configure_logging("INFO")
    httpd = make_server(host, port, data_dir=data_dir, live=live)
    log.info("Job Placement Assistant console on http://%s:%d (mode=%s)",
             host, port, "live" if live else "demo")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(serve(port=int(os.environ.get("PORT", 8080))))
