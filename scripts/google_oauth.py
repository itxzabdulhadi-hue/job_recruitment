#!/usr/bin/env python3
"""Mint a Google OAuth refresh token for live mode (Option B).

Run once on a machine with a browser:

    python scripts/google_oauth.py

Requires an OAuth *Desktop app* client in Google Cloud with the Forms, Sheets,
Gmail and Calendar APIs enabled. The refresh token it prints goes into
GOOGLE_OAUTH_REFRESH_TOKEN; it does not expire unless revoked.

Nothing is written to disk except a temporary token file you can delete.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

SCOPES = [
    "https://www.googleapis.com/auth/forms.body.readonly",
    "https://www.googleapis.com/auth/forms.responses.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.events",
]


def main() -> int:
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print("Install the OAuth helper first:\n"
              "  pip install google-auth-oauthlib\n", file=sys.stderr)
        return 2

    creds_path = Path("client_secret.json")
    if not creds_path.exists():
        print("Place your Desktop-app OAuth client at ./client_secret.json\n"
              "Google Cloud -> APIs & Services -> Credentials -> Create credentials\n"
              "-> OAuth client ID -> Desktop app\n", file=sys.stderr)
        return 2

    flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent",
                                  authorization_prompt_message="Opening your browser…")

    print("\n" + "=" * 70)
    print("Add these to .env and set APP_MODE=live\n")
    data = json.loads(creds_path.read_text())
    installed = data.get("installed") or data.get("web") or {}
    print(f"GOOGLE_OAUTH_CLIENT_ID={installed.get('client_id', '')}")
    print(f"GOOGLE_OAUTH_CLIENT_SECRET={installed.get('client_secret', '')}")
    print(f"GOOGLE_OAUTH_REFRESH_TOKEN={creds.refresh_token}")
    print("=" * 70)
    print("\nVerify with:  python -m app.cli --live init")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
