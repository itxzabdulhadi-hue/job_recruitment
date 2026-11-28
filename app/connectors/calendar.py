"""Google Calendar + Meet connector.

Interview events are created with `conferenceDataVersion=1` and a
`hangoutsMeet` conference request, which makes Google mint the Meet link as part
of the same call. That link is what we email and what we store in the CRM.

`LocalCalendar` produces deterministic `meet.google.com/xxx-yyyy-zzz` links so
the demo and tests are reproducible.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from app.connectors.base import CalendarConnector
from app.connectors.http import HttpTransport
from app.core.errors import PermanentError

log = logging.getLogger("jpa.calendar")
API = "https://www.googleapis.com/calendar/v3"

_ALPHABET = "abcdefghijklmnopqrstuvwxyz"


def _fake_meet_link(seed: str) -> str:
    h = hashlib.sha256(seed.encode()).hexdigest()
    letters = "".join(_ALPHABET[int(c, 16) % 26] for c in h[:3])
    digits = "".join(str(int(c, 16) % 10) for c in h[3:7])
    more = "".join(_ALPHABET[int(c, 16) % 26] for c in h[7:10])
    return f"https://meet.google.com/{letters}-{digits}-{more}"


class LocalCalendar(CalendarConnector):  # type: ignore[misc]
    name = "local-calendar"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "events.json"
        self._events: dict[str, dict[str, Any]] = (
            json.loads(self.path.read_text()) if self.path.exists() else {}
        )

    def _save(self) -> None:
        self.path.write_text(json.dumps(self._events, indent=2, default=str))

    def create_interview_event(self, *, title: str, description: str, start_iso: str,
                               end_iso: str, timezone: str, attendees: list[str],
                               location: str = "", event_key: str | None = None,
                               reminder_minutes: list[int] | None = None) -> dict[str, Any]:
        key = event_key or f"{title}:{start_iso}"
        if key in self._events:  # idempotent: same interview -> same event
            return self._events[key]
        event = {
            "event_id": "evt_" + hashlib.sha256(key.encode()).hexdigest()[:12],
            "title": title,
            "description": description,
            "start": start_iso,
            "end": end_iso,
            "timezone": timezone,
            "attendees": attendees,
            "location": location,
            "meet_link": _fake_meet_link(key),
            "html_link": "",
            "status": "confirmed",
            "reminders": [{"method": "email", "minutes": m}
                          for m in (reminder_minutes or [1440, 60])],
            "event_key": key,
        }
        self._events[key] = event
        self._save()
        log.info("calendar: created %s -> %s", title, event["meet_link"])
        return event

    def cancel_event(self, event_id: str) -> bool:
        for key, ev in list(self._events.items()):
            if ev["event_id"] == event_id:
                ev["status"] = "cancelled"
                self._save()
                return True
        return False

    def list_events(self) -> list[dict[str, Any]]:
        return list(self._events.values())


class GoogleCalendar(CalendarConnector):  # type: ignore[misc]
    name = "google-calendar"

    def __init__(self, *, credentials: Any, calendar_id: str = "primary",
                 transport: HttpTransport | None = None) -> None:
        self.credentials = credentials
        self.calendar_id = calendar_id
        self.http = transport or HttpTransport()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.credentials.token()}"}

    def create_interview_event(self, *, title: str, description: str, start_iso: str,
                               end_iso: str, timezone: str, attendees: list[str],
                               location: str = "", event_key: str | None = None,
                               reminder_minutes: list[int] | None = None) -> dict[str, Any]:
        if event_key:
            found = self._find_by_key(event_key)
            if found:
                log.info("calendar dedupe: event exists for %s", event_key)
                return found
        body = {
            "summary": title,
            "description": description + (f"\n\n[JPA:{event_key}]" if event_key else ""),
            "start": {"dateTime": start_iso, "timeZone": timezone},
            "end": {"dateTime": end_iso, "timeZone": timezone},
            "location": location,
            "attendees": [{"email": a} for a in attendees if a],
            "conferenceData": {"createRequest": {
                "requestId": event_key or title,
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }},
            "reminders": {"useDefault": False, "overrides": [
                {"method": "email", "minutes": m} for m in (reminder_minutes or [1440, 60])
            ]},
        }
        resp = self.http.post(
            f"{API}/calendars/{self.calendar_id}/events",
            headers=self._headers(),
            params={"conferenceDataVersion": 1, "sendUpdates": "all"},
            json_body=body,
        )
        entry_points = (resp.get("conferenceData") or {}).get("entryPoints") or []
        meet = next((e.get("uri") for e in entry_points if e.get("entryPointType") == "video"), "")
        return {
            "event_id": resp.get("id", ""),
            "title": title,
            "start": start_iso,
            "end": end_iso,
            "timezone": timezone,
            "attendees": attendees,
            "location": location,
            "meet_link": meet,
            "html_link": resp.get("htmlLink", ""),
            "status": resp.get("status", "confirmed"),
            "event_key": event_key or "",
        }

    def _find_by_key(self, event_key: str) -> dict[str, Any] | None:
        resp = self.http.get(f"{API}/calendars/{self.calendar_id}/events",
                             headers=self._headers(),
                             params={"privateExtendedProperty": f"jpa_event_key={event_key}",
                                     "maxResults": 5})
        items = resp.get("items") or []
        if not items:
            return None
        item = items[0]
        endpoints = (item.get("conferenceData") or {}).get("entryPoints") or []
        return {
            "event_id": item.get("id", ""),
            "title": item.get("summary", ""),
            "start": (item.get("start") or {}).get("dateTime", ""),
            "end": (item.get("end") or {}).get("dateTime", ""),
            "timezone": (item.get("start") or {}).get("timeZone", ""),
            "attendees": [a.get("email") for a in item.get("attendees", [])],
            "location": item.get("location", ""),
            "meet_link": next((e.get("uri") for e in endpoints
                               if e.get("entryPointType") == "video"), ""),
            "html_link": item.get("htmlLink", ""),
            "status": item.get("status", ""),
            "event_key": event_key,
        }

    def cancel_event(self, event_id: str) -> bool:
        try:
            self.http.delete(f"{API}/calendars/{self.calendar_id}/events/{event_id}",
                             headers=self._headers(), params={"sendUpdates": "all"})
            return True
        except PermanentError:
            return False
