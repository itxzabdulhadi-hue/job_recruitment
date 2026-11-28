#!/usr/bin/env python3
"""Create the custom contact properties this agent needs in HubSpot.

Idempotent: existing properties are left untouched.

    HUBSPOT_TOKEN=pat-… python scripts/hubspot_setup.py

The free tier has no custom objects, so only *contact* properties are created
here; jobs/matches/outreach live in the attached local mirror and are written
back to the contact as notes (see app/connectors/crm_hubspot.py).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from app.connectors.crm_hubspot import CONTACT_PROPS

API = "https://api.hubapi.com/crm/v3/properties/contacts"

LABELS = {
    "jpa_client_id": "JPA Client ID",
    "jpa_client_code": "JPA Client Code",
    "jpa_dedupe_key": "JPA Dedupe Key",
    "jpa_skills": "JPA Skills",
    "jpa_certifications": "JPA Certifications",
    "jpa_availability": "JPA Availability",
    "jpa_schedule_constraints": "JPA Schedule Constraints",
    "jpa_transport": "JPA Transport",
    "jpa_languages": "JPA Languages",
    "jpa_barriers": "JPA Barriers (confidential)",
    "jpa_accommodations": "JPA Accommodations (confidential)",
    "jpa_job_types": "JPA Preferred Job Types",
    "jpa_salary_expectation": "JPA Salary Expectation",
    "jpa_consent_share_cv": "JPA Consent to Share CV",
    "jpa_consent_at": "JPA Consent Timestamp",
    "jpa_consent_version": "JPA Consent Text Version",
    "jpa_pipeline_stage": "JPA Pipeline Stage",
    "jpa_work_history": "JPA Work History",
    "jpa_max_commute": "JPA Max Commute (minutes)",
}


def main() -> int:
    token = os.environ.get("HUBSPOT_TOKEN", "")
    if not token:
        print("HUBSPOT_TOKEN is required", file=sys.stderr)
        return 2

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    created, skipped, failed = 0, 0, 0
    for prop in sorted(set(CONTACT_PROPS.values())):
        if prop in {"firstname", "lastname", "email", "phone", "city", "zip"}:
            skipped += 1
            continue
        body = {
            "name": prop,
            "label": LABELS.get(prop, prop.replace("jpa_", "JPA ").title()),
            "type": "string",
            "fieldType": "textarea" if prop in {"jpa_work_history", "jpa_barriers",
                                                "jpa_accommodations", "jpa_skills"}
            else "text",
            "groupName": "jobplacementassistant",
        }
        resp = httpx.post(API, headers=headers, json=body, timeout=20)
        if resp.status_code == 201:
            created += 1
            print(f"  created {prop}")
        elif resp.status_code == 409:
            skipped += 1
            print(f"  exists  {prop}")
        else:
            failed += 1
            print(f"  FAILED  {prop}: {resp.status_code} {resp.text[:160]}")
    print(f"\ncreated={created} skipped={skipped} failed={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
