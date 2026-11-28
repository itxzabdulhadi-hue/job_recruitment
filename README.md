# Job Placement Assistant

An end-to-end automation agent for a job-placement specialist. One form
submission becomes a CRM record, a CV PDF emailed to the client, a ranked
shortlist with human-readable reasons, and a specialist alert — with an audit
trail of every step, no duplicate records, and **no email to an employer without
consent on file and a human click.**

```mermaid
flowchart LR
  subgraph in[Trigger]
    F[Google Form] --> W[webhook / n8n]
  end
  W --> A[A · Intake]
  A --> CRM[(CRM<br/>source of truth)]
  A --> B[B · CV build]
  A --> C[C · Match]
  C -->|daily + on create| MKT[[Adzuna · Jooble]]
  B --> PDF[CV PDF]
  CRM -.projector.-> S[[Sheets<br/>derived, read-only]]
  C --> H{Specialist<br/>approval}
  H -->|approve| D[D · Outreach]
  PDF --> D
  D --> H2[Employer reply]
  H2 --> E[E · Interview]
  E --> F2[F · Follow-up 30/60/90]
  F2 --> CRM
  A & B & C & D & E & F2 -.-> AUD[(audit.jsonl<br/>hash-chained)]
```

---

## Quick start (no credentials)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python -m app.cli smoke      # full end-to-end demo: intake → 90-day follow-up
python -m app.cli serve      # http://localhost:8080  (specialist console)
pytest                       # 179 tests, ~8 s
```

`smoke` writes real artefacts to `runtime/smoke/`: open the CV PDF in
`cv/`, the sent mail in `mail/sent/`, the derived spreadsheet in `sheets/`, and
`audit.jsonl` for the trail. Nothing leaves the machine.

Going live takes ~45 minutes of credential setup — see
**[docs/setup.md](docs/setup.md)**.

---

## What it does

| Flow | Trigger | Outcome |
|---|---|---|
| **A · Intake** | form response | validated + deduped client in CRM, Sheets row, CV built, welcome mail, specialist task |
| **B · CV** | new client / CV-relevant edit | A4 PDF stored in CRM and emailed to the client for approval |
| **C · Match** | daily 07:00 **and** on client creation | vacancies from Adzuna + Jooble, normalised, deduped across sources, weighted 0–100 score with reasons and gaps, top 8 to the specialist |
| **D · Outreach** | specialist approves a match | employer email **with CV attached**, client shortlist mail, CRM log, 3- and 7-day chase-ups |
| **E · Interview** | employer replies yes, or specialist asks | Calendar event + auto Meet link, invites to client/employer/specialist, confirmations, 24 h and 2 h reminders |
| **F · Follow-up** | daily sweep | post-interview check-ins, then 30/60/90-day placement check-ins, outcome capture, CRM stage update |

Each flow runs inside one envelope (`app/flows/base.py`) that gives it, for free:

- **idempotency** — a deterministic key per `(flow, subject, event)`; a replay or
  a doubled webhook returns `duplicate` instead of acting twice;
- **retry with backoff + jitter**, then a **dead-letter queue** — never a silent drop;
- **audit** — one hash-chained JSONL record per step;
- **independent failure** — a dead employer API doesn't stop the CV email.

---

## Design rules the code enforces

1. **CRM is the only source of truth.** `flows/sheets_sync.py` is the sole module
   that writes to Sheets, and it writes *from* the CRM. There is no dual-write
   path — not a config option, an architectural boundary.
2. **Humans decide.** The agent scores and recommends. Sending a CV to an
   employer is a draft until `flows.flags.employer_email_autosend` is turned on;
   `auto_advance_pipeline` is off, so no client is ever marked `placed` by the
   agent.
3. **Consent gates every share.** `privacy.require_consent_before_sharing` is
   checked before Flow D touches an employer address, and no flag combination
   bypasses it.
4. **Config over hardcoding.** Thresholds, weights, copy, table names and tab
   names live in `config/config.yaml`; secrets only in env. Weights that don't sum
   to 1.0, or a missing safety flag, stop startup with a precise message.
5. **Only open job APIs.** Adzuna and Jooble. Indeed and LinkedIn expose no
   public feed API, so they are not sources.
6. **Every score is explainable.** Each match ships with per-dimension points,
   the reasons that earned them, the gaps that didn't, and a "1 certification
   away" flag when one credential would move it into contention.

---

## Layout

```
app/
  core/         config · audit (hash chain) · state (ledger, locks, DLQ) ·
                errors (taxonomy, retry) · models · compose · context (wiring)
  connectors/   crm_sqlite · crm_airtable · crm_hubspot · forms · sheets ·
                mail · calendar · http · jobs (Adzuna/Jooble/dedupe)
  matching/     scorer.py — weighted 0–100, reasons + gaps
  cv/           renderer.py + templates/cv.html.j2 → PDF
  flows/        a_intake · b_cv · c_matching · d_outreach · e_interview ·
                f_followup · base (envelope) · sheets_sync · orchestrator
  server/       specialist console + webhook (stdlib HTTP, no framework)
  cli.py        every capability, scriptable
config/config.yaml    behaviour, thresholds, copy, table names
docs/                 architecture · intake form spec · CRM model · CV pipeline ·
                      job API schema · matching logic · errors & audit ·
                      test plan · setup & credentials · config reference
n8n/                  5 importable workflows + native-node mapping
tests/                179 tests: models, matching, flows, idempotency,
                      consent, resilience, connectors, HTTP API
```

---

## The specialist console

`python -m app.cli serve` → `http://localhost:8080`

- **Needs action** — matches awaiting approval, blocked flows with the reason,
  overdue tasks.
- **Clients** — pipeline stage, consent status, CV link.
- **Matches** — score, the per-dimension breakdown, approve / decline with a note.
- **Ops** — dead-letter queue (with replay), sheet sync status, audit-chain
  integrity.

Approve/decline from the console, or from the approval link in the specialist
alert email (`/approvals/<client_id>`). Both routes hit the same write-once
decision, so a double click — or a stale link — is a no-op, not a second email.
Set `PUBLIC_BASE_URL` to your HTTPS origin so those links work outside the box.

---

## Documentation

| Doc | Read it for |
|---|---|
| [docs/architecture.md](docs/architecture.md) | the system view, data direction, failure boundaries, deployment shapes |
| [docs/setup.md](docs/setup.md) | install, run, and the **credential checklist** |
| [docs/config_reference.md](docs/config_reference.md) | every config key, defaults, and why |
| [docs/intake_form_spec.md](docs/intake_form_spec.md) | all 18 questions, option sets, consent wording, mapping rules |
| [docs/crm_data_model.md](docs/crm_data_model.md) | 11 tables, relationships, pipeline state machine, Airtable/HubSpot setup |
| [docs/cv_pipeline.md](docs/cv_pipeline.md) | HTML → PDF, ATS constraints, why no photo |
| [docs/job_api_schema.md](docs/job_api_schema.md) | normalized vacancy schema + cross-source dedupe |
| [docs/matching_logic.md](docs/matching_logic.md) | the scoring curves, worked examples, threshold tuning |
| [docs/error_handling_and_audit.md](docs/error_handling_and_audit.md) | taxonomy, retry, DLQ, audit chain, what the specialist is told |
| [docs/test_plan.md](docs/test_plan.md) | the 8-step end-to-end scenario and its 38 assertions |
| [n8n/native-node-map.md](n8n/native-node-map.md) | node-by-node rebuild in stock n8n nodes |

---

## Requirements and limits

- Python 3.11+; `jinja2`, `PyYAML`, `httpx`, `xhtml2pdf` (+ `reportlab` fallback).
- Demo mode is fully offline and deterministic — the default on purpose.
- Adzuna and Jooble need free API keys; without them the fixture feed is used and
  the audit says so.
- Google needs Workspace domain-wide delegation **or** an OAuth refresh token
  (personal Gmail is fine).
- Live Google/Adzuna calls are exercised by unit tests against recorded shapes,
  not against the real endpoints in this repo's CI — run
  `python -m app.cli --live intake --fixture form_submission` once after
  configuring credentials to confirm.
- The agent recommends; it does not decide. That is the point.
