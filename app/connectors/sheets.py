"""Google Sheets connector — a derived, read-only projection of the CRM.

Two implementations:
  * `GoogleSheets` — live, via Sheets API v4 (values.batchUpdate + protected
    ranges). It refuses to write unless the caller passes `derived=True`, which
    is how the "never dual-write" rule is enforced in code rather than convention.
  * `LocalSheets` — offline mirror writing CSV+JSON under runtime/sheets/, used by
    demo mode and the test-suite (it makes "verify Sheets sync" trivial).

Both are *upsert + tombstone-free*: a tab is fully reconciled from the CRM each
time, and a no-op write (identical content hash) is skipped so repeated flow
runs cannot produce duplicate rows or churn.
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from app.connectors.base import SheetsConnector
from app.connectors.http import HttpTransport
from app.core.errors import PermanentError

log = logging.getLogger("jpa.sheets")
API = "https://sheets.googleapis.com/v4/spreadsheets"


def _rows_hash(headers: list[str], rows: list[dict[str, Any]]) -> str:
    payload = json.dumps({"h": headers,
                          "r": [[str(r.get(h, "")) for h in headers] for r in rows]},
                         sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


class LocalSheets(SheetsConnector):  # type: ignore[misc]
    name = "local-sheets"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._state_path = self.root / "_sync_state.json"
        self._state: dict[str, str] = (
            json.loads(self._state_path.read_text()) if self._state_path.exists() else {}
        )
        self.write_count = 0
        self.skipped_count = 0

    def _paths(self, tab: str) -> tuple[Path, Path]:
        safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in tab)
        return self.root / f"{safe}.csv", self.root / f"{safe}.json"

    def sync_tab(self, tab: str, headers: list[str], rows: list[dict[str, Any]],
                 *, derived: bool = True) -> dict[str, Any]:
        if not derived:
            raise PermanentError(
                "Sheets is a derived view of the CRM. Use flows/sheets_sync.py — "
                "direct writes would create a second source of truth."
            )
        digest = _rows_hash(headers, rows)
        if self._state.get(tab) == digest:
            self.skipped_count += 1
            return {"tab": tab, "rows": len(rows), "changed": False, "hash": digest}
        csv_path, json_path = self._paths(tab)
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({h: _cell(row.get(h)) for h in headers})
        json_path.write_text(json.dumps(
            {"tab": tab, "headers": headers, "rows": rows,
             "generated_from": "crm", "read_only": True}, indent=2, default=str))
        self._state[tab] = digest
        self._state_path.write_text(json.dumps(self._state, indent=2))
        self.write_count += 1
        log.info("sheets sync: %s (%d rows) written", tab, len(rows))
        return {"tab": tab, "rows": len(rows), "changed": True, "hash": digest}

    def read_tab(self, tab: str) -> list[dict[str, Any]]:
        _, json_path = self._paths(tab)
        if not json_path.exists():
            return []
        return json.loads(json_path.read_text())["rows"]

    def list_tabs(self) -> list[str]:
        return sorted(p.stem for p in self.root.glob("*.json") if not p.name.startswith("_"))


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (list, tuple)):
        return "; ".join(str(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, default=str)
    return str(value)


class GoogleSheets(SheetsConnector):  # type: ignore[misc]
    name = "google-sheets"

    def __init__(self, *, spreadsheet_id: str, credentials: Any,
                 transport: HttpTransport | None = None) -> None:
        if not spreadsheet_id:
            raise PermanentError("Google Sheets requires SYNC_SPREADSHEET_ID")
        self.spreadsheet_id = spreadsheet_id
        self.credentials = credentials
        self.http = transport or HttpTransport()

    def _headers(self) -> dict[str, str]:
        token = self.credentials.token()  # google-auth Credentials
        return {"Authorization": f"Bearer {token}"}

    def _ensure_tab(self, tab: str) -> None:
        meta = self.http.get(f"{API}/{self.spreadsheet_id}",
                             headers=self._headers(),
                             params={"fields": "sheets.properties.title"})
        titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
        if tab not in titles:
            self.http.post(f"{API}/{self.spreadsheet_id}:batchUpdate",
                           headers=self._headers(),
                           json_body={"requests": [{"addSheet": {"properties": {"title": tab}}}]})
            log.info("created Sheets tab %s", tab)

    def sync_tab(self, tab: str, headers: list[str], rows: list[dict[str, Any]],
                 *, derived: bool = True) -> dict[str, Any]:
        if not derived:
            raise PermanentError(
                "Sheets is a derived view of the CRM. Use flows/sheets_sync.py."
            )
        self._ensure_tab(tab)
        values = [headers] + [[_cell(r.get(h)) for h in headers] for r in rows]
        # Clear then write: guarantees no stale rows linger (no duplicates ever)
        self.http.post(
            f"{API}/{self.spreadsheet_id}/values/{tab}!A1:ZZZ:clear",
            headers=self._headers(), json_body={},
        )
        self.http.put(
            f"{API}/{self.spreadsheet_id}/values/{tab}!A1",
            headers=self._headers(),
            params={"valueInputOption": "USER_ENTERED"},
            json_body={"range": f"{tab}!A1", "majorDimension": "ROWS", "values": values},
        )
        return {"tab": tab, "rows": len(rows), "changed": True,
                "hash": _rows_hash(headers, rows)}

    def protect_tab(self, tab: str, *, description: str = "Synced from CRM — read only") -> None:
        meta = self.http.get(f"{API}/{self.spreadsheet_id}",
                             headers=self._headers(),
                             params={"fields": "sheets.properties(sheetId,title)"})
        sheet_id = next((s["properties"]["sheetId"] for s in meta.get("sheets", [])
                         if s["properties"]["title"] == tab), None)
        if sheet_id is None:
            return
        self.http.post(f"{API}/{self.spreadsheet_id}:batchUpdate", headers=self._headers(),
                       json_body={"requests": [{"addProtectedRange": {"protectedRange": {
                           "range": {"sheetId": sheet_id},
                           "description": description,
                           "warningOnly": False,
                       }}}]})

    def read_tab(self, tab: str) -> list[dict[str, Any]]:
        resp = self.http.get(f"{API}/{self.spreadsheet_id}/values/{tab}",
                             headers=self._headers())
        values = resp.get("values", [])
        if not values:
            return []
        headers, body = values[0], values[1:]
        return [{h: (row[i] if i < len(row) else "") for i, h in enumerate(headers)} for row in body]

    def list_tabs(self) -> list[str]:
        meta = self.http.get(f"{API}/{self.spreadsheet_id}", headers=self._headers(),
                             params={"fields": "sheets.properties.title"})
        return [s["properties"]["title"] for s in meta.get("sheets", [])]
