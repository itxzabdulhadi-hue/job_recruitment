"""Gmail connector.

Rules encoded here, not in the flows:
  * Employer-facing mail is DRAFTED by default (config: flows.flags.
    employer_email_autosend=false) and can only be SENT with an explicit
    `approval_token` that the flow supplies after a human approved the match.
  * Every message carries a deterministic `message_key` in the
    `X-JPA-Message-Key` header, so a retried send is de-duplicated rather than
    double-sending (Gmail search on that header before sending).
  * LocalMail writes .eml files to runtime/mail/ — audit-friendly and lets tests
    assert on exact copy without a mailbox.
"""
from __future__ import annotations

import base64
import email.message
import json
import logging
import mimetypes
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any

from app.connectors.base import MailConnector
from app.connectors.http import HttpTransport
from app.core.errors import ConsentError, PermanentError

log = logging.getLogger("jpa.mail")
API = "https://gmail.googleapis.com/gmail/v1/users/me"


class LocalMail(MailConnector):  # type: ignore[misc]
    name = "local-mail"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "index.jsonl"

    def _sent_keys(self) -> set[str]:
        if not self.index_path.exists():
            return set()
        keys = set()
        for line in self.index_path.read_text().splitlines():
            try:
                keys.add(json.loads(line)["message_key"])
            except Exception:
                continue
        return keys

    def send(self, *, to: str, subject: str, body: str, attachments: list[str] | None = None,
             draft: bool = False, cc: list[str] | None = None,
             message_key: str | None = None, approval_token: str | None = None,
             employer_facing: bool = False) -> dict[str, Any]:
        key = message_key or f"{to}:{subject}"
        if not draft and key in self._sent_keys():
            log.info("mail dedupe: %s already sent", key)
            return {"status": "duplicate_skipped", "message_key": key, "id": "",
                    "draft": False}
        msg = email.message.EmailMessage()
        msg["From"] = "specialist@placementdesk.test"
        msg["To"] = to
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain="placementdesk.test")
        msg["X-JPA-Message-Key"] = key
        msg["X-JPA-Mode"] = "draft" if draft else "sent"
        msg.set_content(body)
        for path in attachments or []:
            p = Path(path)
            if not p.exists():
                raise PermanentError(f"attachment missing: {path}")
            ctype, encoding = mimetypes.guess_type(p.name)
            maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
            msg.add_attachment(p.read_bytes(), maintype=maintype, subtype=subtype,
                               filename=p.name)
        msg_id = f"local-{abs(hash(key)) % 10**10}"
        out_dir = self.root / ("drafts" if draft else "sent")
        out_dir.mkdir(exist_ok=True)
        path = out_dir / f"{msg_id}.eml"
        path.write_bytes(bytes(msg))
        record = {"message_key": key, "to": to, "subject": subject, "draft": draft,
                  "id": msg_id, "path": str(path), "attachments": attachments or [],
                  "status": "drafted" if draft else "sent"}
        if not draft:
            with self.index_path.open("a") as fh:
                fh.write(json.dumps(record) + "\n")
        return record


class Gmail(MailConnector):  # type: ignore[misc]
    name = "gmail"

    def __init__(self, *, credentials: Any, sender: str,
                 transport: HttpTransport | None = None) -> None:
        self.credentials = credentials
        self.sender = sender
        self.http = transport or HttpTransport()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.credentials.token()}"}

    def _already_sent(self, key: str) -> str | None:
        resp = self.http.get(f"{API}/messages", headers=self._headers(),
                             params={"q": f'header:X-JPA-Message-Key:"{key}"', "maxResults": 5})
        msgs = resp.get("messages") or []
        if msgs:
            return msgs[0]["id"]
        return None

    def send(self, *, to: str, subject: str, body: str, attachments: list[str] | None = None,
             draft: bool = False, cc: list[str] | None = None,
             message_key: str | None = None, approval_token: str | None = None,
             employer_facing: bool = False) -> dict[str, Any]:
        if employer_facing and not draft and not approval_token:
            raise ConsentError(
                "Employer-facing email requires an explicit approval token "
                "(human-in-the-loop, config flows.flags.employer_email_autosend)"
            )
        key = message_key or f"{to}:{subject}"
        if not draft:
            existing = self._already_sent(key)
            if existing:
                log.info("gmail dedupe: %s already sent as %s", key, existing)
                return {"status": "duplicate_skipped", "id": existing, "message_key": key}

        mime = email.message.EmailMessage()
        mime["From"] = self.sender
        mime["To"] = to
        if cc:
            mime["Cc"] = ", ".join(cc)
        mime["Subject"] = subject
        mime["X-JPA-Message-Key"] = key
        mime.set_content(body)
        for path in attachments or []:
            p = Path(path)
            if not p.exists():
                raise PermanentError(f"attachment missing: {path}")
            ctype, _ = mimetypes.guess_type(p.name)
            maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
            mime.add_attachment(p.read_bytes(), maintype=maintype, subtype=subtype,
                                filename=p.name)
        raw = base64.urlsafe_b64encode(bytes(mime)).decode()
        if draft:
            resp = self.http.post(f"{API}/drafts", headers=self._headers(),
                                  json_body={"message": {"raw": raw}})
            return {"status": "drafted", "id": resp.get("id", ""), "message_key": key,
                    "draft": True}
        resp = self.http.post(f"{API}/messages/send", headers=self._headers(),
                              json_body={"raw": raw})
        return {"status": "sent", "id": resp.get("id", ""), "message_key": key, "draft": False}
