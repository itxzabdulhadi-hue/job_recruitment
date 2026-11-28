# n8n workflows

Two ways to run this system on n8n:

1. **Delegated (recommended)** — n8n owns *triggers and credentials*, this repo owns
   *logic*. Every node that talks to Google/CRM/marketplaces is replaced by one
   HTTP Request node against the agent's API, so the business rules, scoring and
   idempotency live in version control and are testable. That is
   [`job-placement-assistant.workflow.json`](job-placement-assistant.workflow.json).
2. **Native** — if you would rather see every hop as a first-class n8n node
   (Google Sheets, Gmail, Google Calendar, Airtable), the node-by-node mapping is
   in [`native-node-map.md`](native-node-map.md).

## Import

n8n → **Workflows → Import from File** → `job-placement-assistant.workflow.json`,
then set these credentials/variables (n8n → **Settings → Variables**):

| Variable | Used by |
|---|---|
| `JPA_BASE_URL` | every HTTP node (e.g. `https://your-agent.example.com`) |
| `JPA_SPECIALIST_TOKEN` | header auth on the agent (optional, configure in `config.yaml`) |

## Webhooks it exposes

| n8n webhook path | Calls | Purpose |
|---|---|---|
| `POST /webhook/jpa-intake` | `POST /hooks/intake` | Google Form response → Flow A → B → C |
| `POST /webhook/jpa-approve` | `POST /api/matches/{id}/approve` | Specialist approval → Flow D |
| `POST /webhook/jpa-interview` | `POST /api/interviews` | Employer interest → Flow E |
| `POST /webhook/jpa-outcome` | `POST /api/followups/{id}/outcome` | Reply received → Flow F |
| `GET /webhook/jpa-daily` (cron 07:00) | `POST /api/daily` | Scheduled matching + follow-ups |
| `GET /webhook/jpa-dlq` (cron hourly) | `POST /api/dlq/replay` | Retry parked payloads |

## Google Form → n8n

Google Forms has no native webhook, so use the **Google Sheets trigger**: point the
intake form at a response spreadsheet and use *Google Sheets Trigger → Row Added*,
then map the row with the `Code` node (already included) which converts the sheet
row to the canonical `answers` object. (Apps Script `onFormSubmit` + `UrlFetchApp`
works identically if you prefer push over poll.)

The workflow ships with a **test mode** toggle: when `MODE=demo` the Code node
injects the fixture from `tests/fixtures/form_submission.json`, so you can run the
whole flow in n8n without creating a real form.
