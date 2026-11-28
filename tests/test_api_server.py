"""HTTP API tests — the same surface n8n / Google Apps Script drive."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from app.server.web import make_server
from tests.helpers import load_fixture


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    data = tmp_path_factory.mktemp("api")
    httpd = make_server("127.0.0.1", 0, data_dir=data, live=False)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()
    httpd.server_close()


def _post(base: str, path: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        base + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _get(base: str, path: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(base + path, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


class TestEndpoints:
    def test_health(self, server):
        status, body = _get(server, "/api/health")
        assert status == 200
        payload = json.loads(body)
        assert payload["status"] == "ok"
        assert payload["audit_chain_valid"] is True

    def test_dashboard_renders(self, server):
        status, html = _get(server, "/")
        assert status == 200
        assert "Job Placement Assistant" in html
        assert "<table" in html

    def test_intake_webhook_runs_the_whole_chain(self, server):
        status, body = _post(server, "/hooks/intake", load_fixture("form_submission"))
        assert status == 200
        assert body["status"] == "ok"
        counters = body["counters"]
        assert counters["client_code"]
        assert counters["B_cv_status"] == "ok"
        assert counters["C_matching_status"] == "ok"
        assert counters["welcome_email"] == "sent"

    def test_replay_is_deduped(self, server):
        _post(server, "/hooks/intake", load_fixture("form_submission"))
        status, body = _post(server, "/hooks/intake", load_fixture("form_submission"))
        assert body["status"] == "duplicate"

    def test_state_and_approval_flow(self, server):
        _, body = _post(server, "/hooks/intake", load_fixture("form_submission"))
        status, raw = _get(server, "/api/state")
        state = json.loads(raw)
        match = next(m for m in state["matches"] if m["status"] == "recommended")

        status, approved = _post(server, f"/api/matches/{match['match_id']}/approve",
                                 {"note": "looks good"})
        assert status == 200
        assert approved["status"] == "ok"
        assert approved["outreach"]["counters"]["client_outreach"] == "sent"

        status, iv = _post(server, "/api/interviews",
                           {"match_id": match["match_id"], "starts_at": "2026-12-09 10:00"})
        assert iv["status"] == "ok"
        assert iv["counters"]["meet_link"].startswith("https://meet.google.com/")

    def test_decline(self, server):
        _, body = _post(server, "/hooks/intake", load_fixture("form_submission"))
        _, raw = _get(server, "/api/state")
        state = json.loads(raw)
        match = next(m for m in state["matches"] if m["status"] == "recommended")
        _, resp = _post(server, f"/api/matches/{match['match_id']}/decline", {"note": "no"})
        assert resp["decision"] == "declined"

    def test_unknown_route_is_404(self, server):
        status, _ = _get(server, "/nope")
        assert status == 404

    def test_bad_json_is_400(self, server):
        req = urllib.request.Request(server + "/hooks/intake", data=b"{not json",
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=10)
        assert exc.value.code == 400

    def test_approvals_page(self, server):
        _, body = _post(server, "/hooks/intake", load_fixture("form_submission"))
        _, raw = _get(server, "/api/state")
        state = json.loads(raw)
        client_id = state["clients"][0]["client_id"]
        status, html = _get(server, f"/approvals/{client_id}")
        assert status == 200
        assert "Consent" in html

    def test_daily_endpoint(self, server):
        status, resp = _post(server, "/api/daily", {"as_of": "2026-12-10"})
        assert status == 200
        assert resp["matching"]["status"] in {"ok", "duplicate"}
        assert "report" in resp

    def test_dlq_endpoint(self, server):
        status, resp = _post(server, "/api/dlq/replay", {})
        assert status == 200
        assert "processed" in resp
