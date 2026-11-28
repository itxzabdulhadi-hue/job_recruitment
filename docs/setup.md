# Setup and run instructions

Two paths: **demo (5 minutes, no accounts)** and **live (≈45 minutes, real
integrations)**. Start with demo — it exercises every flow and produces real CV
PDFs, emails and Sheets files you can inspect.

---

## 0. Requirements

| | |
|---|---|
| Python | 3.11+ (3.10 works) |
| Disk | ~50 MB for the venv, a few MB per client for artefacts |
| Network | none for demo mode |

```bash
git clone <this repo> && cd job_recruitment
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

---

## 1. Demo mode — no credentials

```bash
# 1. verify the wiring
python -m app.cli init

# 2. run the whole test plan (one client, intake → 90-day follow-up)
python -m app.cli smoke

# 3. start the specialist console
python -m app.cli --data-dir runtime/demo serve --host 0.0.0.0 --port 8080
#    → http://localhost:8080
```

`smoke` writes everything to `runtime/smoke/`:

| Artefact | What to look at |
|---|---|
| `cv/*/…-cv.pdf` | the CV the client receives (open it) |
| `mail/sent/*.eml` | welcome, CV, shortlist, confirmations (open in any mail client) |
| `mail/drafts/*.eml` | the employer submission — drafted, not sent |
| `sheets/Clients.csv` | the derived reporting view |
| `audit.jsonl` | one line per action, hash-chained |
| `calendar/events.json` | the Meet link |

Submit a new client through the console:

```bash
curl -s -X POST localhost:8080/hooks/intake \
  -H 'Content-Type: application/json' \
  --data @tests/fixtures/form_submission.json | python -m json.tool
```

Run the suite:

```bash
pytest                    # 154 tests, ~6 s
```

---

## 2. Live mode

### 2.1 Pick a CRM (master record)

**Airtable (recommended, free tier)**

1. Create a base called `Job Placement`.
2. Create 9 tables with the columns from `docs/crm_data_model.md` §4 —
   `Clients`, `Employers`, `Jobs`, `Matches`, `Outreach`, `Interviews`,
   `FollowUps`, `Tasks`, `FlowEvents`.
3. Mark `Dedupe Key` **unique** on `Clients` (field settings → *"Prevent duplicate
   values"*). This is what makes re-submissions idempotent at the storage layer.
4. Create a personal access token with `data.records:read/write` on that base.
5. `AIRTABLE_BASE_ID=app…` and `AIRTABLE_API_KEY=pat…` in `.env`.

**HubSpot (alternative)**

1. Private app token with `crm.objects.contacts.read/write`,
   `crm.objects.notes.write`, `crm.objects.tasks.write`.
2. `CRM_PROVIDER=hubspot`, `HUBSPOT_TOKEN=pat-…`.
3. `python scripts/hubspot_setup.py` creates the `jpa_*` custom properties.

### 2.2 Google Workspace

The agent needs: **Forms** (read spec/responses), **Sheets** (read/write),
**Gmail** (send + compose), **Calendar** (events + Meet).

**Option A — service account (Workspace only)**

1. Google Cloud → new project → enable Forms, Sheets, Gmail, Calendar APIs.
2. Create a service account, download the JSON, save outside the repo.
3. In Workspace Admin → Security → API controls → *Domain-wide delegation*, add
   the service-account client ID with the scopes listed in `config.yaml`
   (`google.scopes`), then **authorize**.
4. Set `GOOGLE_SERVICE_ACCOUNT_JSON=/path/to/key.json` and
   `GOOGLE_DELEGATED_USER=specialist@yourdomain.com`.

**Option B — OAuth refresh token (personal Gmail works)**

```bash
pip install google-auth-oauthlib   # only needed for this one-off step
python scripts/google_oauth.py     # opens a browser, prints a refresh token
```

`scripts/hubspot_setup.py` does the HubSpot equivalent (creates the `jpa_*`
contact properties; idempotent). Both scripts read the token from the
environment, never from arguments, so it stays out of your shell history.

Set `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`,
`GOOGLE_OAUTH_REFRESH_TOKEN`.

**Then**

1. Create the intake form: `docs/intake_form_spec.md` §"Creating the live form".
2. Link its responses to a spreadsheet → `SYNC_SPREADSHEET_ID=<id of the *reporting*
   spreadsheet>` (a **different** sheet from the response sheet; the agent
   overwrites it).
3. `INTAKE_FORM_ID=<formId>`, `GMAIL_SENDER=…`, `CALENDAR_ID=primary`.

> ⚠ The response Sheet contains PII (including the barriers question). Keep it
> shared with the specialist only — the agent never copies `barriers` anywhere.

### 2.3 Job marketplaces

| Adzuna | Jooble |
|---|---|
| Register at developer.adzuna.com (free) | Register at jooble.org/api/about (free) |
| `ADZUNA_APP_ID` + `ADZUNA_APP_KEY` | `JOOBLE_API_KEY` |
| `ADZUNA_COUNTRY=gb` (or `us`, `de`, …) | — |

Missing keys do not break anything: the source is disabled and the demo feed is
used, with a log line explaining why.

### 2.4 Go live

```bash
export $(grep -v '^#' .env | xargs)     # or use direnv / your platform's env UI
python -m app.cli init                                   # creates the sheet tabs
python -m app.cli --live intake --fixture form_submission  # one real end-to-end run
```

Then check, in order:

1. the Airtable `Clients` table has one row, with a `CV Document ID`;
2. the reporting spreadsheet's `Clients` tab has one row;
3. the client inbox has the welcome email **and** the CV PDF;
4. the specialist inbox has the match digest;
5. Gmail → Drafts contains the employer submission (not sent).

### 2.5 Serve

```bash
python -m app.cli --live serve --host 0.0.0.0 --port 8080
```

Put it behind HTTPS (Cloudflare Tunnel, Caddy, or your PaaS) and set
`PUBLIC_BASE_URL` so approval links in emails work.

### 2.6 Schedule

| Job | Command | Cadence |
|---|---|---|
| Daily matching + follow-ups + sheets | `python -m app.cli daily` | 07:00 |
| DLQ replay | `python -m app.cli replay` | hourly |

cron:

```cron
0 7 * * *  cd /srv/jpa && ./.venv/bin/python -m app.cli --live daily   >> runtime/daily.log 2>&1
5 * * * *  cd /srv/jpa && ./.venv/bin/python -m app.cli --live replay  >> runtime/dlq.log  2>&1
```

…or use the n8n scheduled workflow (`n8n/scheduled-flows.workflow.json`).

---

## 3. n8n (free tier, optional)

```bash
npx n8n          # or Docker: docker run -it --rm -p 5678:5678 n8nio/n8n
```

Import `n8n/job-placement-assistant.workflow.json`, set the variables
`JPA_BASE_URL` / `JPA_MODE` / `INTAKE_SHEET_ID`, activate. The other four
workflow files cover approval, interview, outcome capture and scheduling.
See `n8n/README.md`.

---

## 4. Required credentials — checklist

| Credential | Env var | Where to get it | Needed for |
|---|---|---|---|
| Airtable personal access token | `AIRTABLE_API_KEY` | airtable.com/create/tokens | CRM (default) |
| Airtable base id | `AIRTABLE_BASE_ID` | base URL `app…` | CRM |
| *or* HubSpot private app token | `HUBSPOT_TOKEN` | HubSpot → Private Apps | CRM (alt) |
| Google service account JSON | `GOOGLE_SERVICE_ACCOUNT_JSON` | Google Cloud IAM | Forms/Sheets/Gmail/Calendar |
| *or* OAuth client id/secret/refresh | `GOOGLE_OAUTH_*` | Google Cloud OAuth consent | same |
| Delegated user | `GOOGLE_DELEGATED_USER` | your Workspace user | impersonation |
| Intake form id | `INTAKE_FORM_ID` | Forms API / URL | intake mapping |
| Reporting spreadsheet id | `SYNC_SPREADSHEET_ID` | Sheets URL | derived view |
| Gmail sender | `GMAIL_SENDER` | the delegated mailbox | all outbound mail |
| Calendar id | `CALENDAR_ID` | `primary` or the calendar's id | interviews |
| Adzuna app id + key | `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | developer.adzuna.com | job search |
| Jooble api key | `JOOBLE_API_KEY` | jooble.org/api/about | job search |

Nothing is stored in the repo. `.env` is gitignored; `config.yaml` reads values
with `${VAR}` and fails fast with a precise message if a required one is missing.

---

## 5. Command reference

```
python -m app.cli init                          verify wiring, create sheet tabs
python -m app.cli intake --fixture form_submission
python -m app.cli intake --email new@x.test --name "New Person"
python -m app.cli cv --client JP-AO-0001 [--force]
python -m app.cli match --client JP-AO-0001
python -m app.cli match --daily
python -m app.cli approve --match m_xxxx [--note "…"] [--employer-email hr@corp.test]
python -m app.cli decline --match m_xxxx [--note "…"]
python -m app.cli interview --match m_xxxx --at "2026-12-08 11:00"
python -m app.cli complete-interview --interview iv_xxxx --outcome yes
python -m app.cli outcome --followup fu_xxxx --outcome no
python -m app.cli daily [--as-of 2026-12-01]
python -m app.cli replay [--limit 25]
python -m app.cli status [--brief]
python -m app.cli audit [--tail 20]
python -m app.cli verify
python -m app.cli smoke
python -m app.cli serve [--host 0.0.0.0] [--port 8080]
```

Global flags: `--data-dir DIR`, `--live`, `--log-level DEBUG`.

---

## 6. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `Missing required environment variable …` at startup | `APP_MODE=live` but a `${VAR}` has no default and is empty | set the variable or keep `APP_MODE=demo` |
| `matching.weights must sum to 1.0` | edited the config | fix the weights (validation is intentional) |
| `Google Sheets requires SYNC_SPREADSHEET_ID` | live mode without a reporting sheet | set it, or run demo mode |
| No employer email sent | by design — it is a **draft** | `flows.flags.employer_email_autosend: true` after you trust the copy |
| `no CV on file` | outreach attempted before a CV existed | approval now generates it automatically; or `app.cli cv --client …` |
| Airtable `HTTP 429` | >5 req/s | already retried with backoff; reduce `flows.C_matching.top_n_per_client` |
| Form submissions not arriving | Forms has no webhook | use the Sheets trigger or Apps Script → `POST /hooks/intake` |
| Console shows a dead letter | a real failure | read the error in the Ops tab, fix the cause, click **Replay queue** |
| `xhtml2pdf … falling back to reportlab` | an unsupported CSS property | harmless; simplify the template CSS if the layout differs |
