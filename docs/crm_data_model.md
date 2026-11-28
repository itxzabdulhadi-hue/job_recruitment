# CRM data model

**The CRM is the single source of truth.** Google Sheets is a derived projection
(`app/flows/sheets_sync.py`), never a write target for business data.

Three interchangeable implementations exist behind one `CRMConnector` protocol
(`app/connectors/base.py`):

| Provider | Config value | Notes |
|---|---|---|
| Airtable | `crm.provider: airtable` | **recommended** free-tier option: 9 tables, one base |
| HubSpot | `crm.provider: hubspot` | contacts/companies/tasks native; jobs, matches, outreach live in the attached mirror |
| SQLite | `crm.provider: demo` | offline/demo, and the local read-model for the console & tests |

The field names below are the Airtable column names, mapped in
`app/connectors/crm_airtable.py::FIELD_MAP`. That mapping is the contract — if you
rename a column, rename it there or startup validation fails.

---

## 1. Entity relationship

```mermaid
erDiagram
    CLIENT ||--o{ MATCH : "scored for"
    CLIENT ||--o{ OUTREACH : "logged against"
    CLIENT ||--o{ INTERVIEW : "invited to"
    CLIENT ||--o{ FOLLOWUP : "checked in on"
    CLIENT ||--o{ DOCUMENT : "CV versions"
    CLIENT ||--o{ FLOWEVENT : "activity"
    CLIENT ||--o{ TASK : "needs action"
    EMPLOYER ||--o{ JOB : "posts"
    JOB ||--o{ MATCH : "matched to"
    JOB ||--o{ INTERVIEW : "interviewed for"
    MATCH ||--o{ OUTREACH : "approved into"
    MATCH ||--o{ INTERVIEW : "progresses to"
    MATCH ||--o{ FOLLOWUP : "generates"

    CLIENT {
        text   client_id PK "cl_<hash>"
        text   client_code UK "JP-AO-0001"
        text   dedupe_key UK "email:<normalised>"
        text   full_name
        text   email
        text   phone
        text   location
        text   postcode
        text   skills "comma list"
        text   certifications "comma list"
        text   availability
        text   schedule_constraints
        text   transport
        int    max_commute_minutes
        text   languages
        text   barriers "CONFIDENTIAL"
        text   accommodations "CONFIDENTIAL"
        text   preferred_job_types
        int    salary_expectation
        bool   consent_share_cv
        text   consent_version
        text   consent_at
        text   pipeline_stage FK
        text   cv_document_id
        int    cv_version
        text   work_history "one job per line"
    }

    EMPLOYER {
        text employer_id PK
        text name
        text contact_name
        text contact_email
        text phone
        text location
        text sector
        text dedupe_key UK "emp:<slug>"
    }

    JOB {
        text job_id PK "job_<fingerprint>"
        text title
        text normalized_title
        text employer_name
        text location_city
        text postcode
        float lat
        float lon
        text description
        text url
        text source "adzuna|jooble|demo"
        text sources "all sources that carried it"
        int  salary_min
        int  salary_max
        text contract_type
        text schedule
        text required_skills
        text required_certifications
        text dedupe_fingerprint UK
    }

    MATCH {
        text  match_id PK "m_<hash>"
        text  client_id FK
        text  job_id FK
        text  client_code
        text  job_title
        text  employer_name
        float score "0-100"
        text  band "excellent|strong|possible|stretch"
        text  reasons
        text  gaps
        text  missing_certifications
        bool  certification_away
        text  status "recommended|approved|declined|shared"
        text  run_id
        text  scored_at
    }

    OUTREACH {
        text outreach_id PK
        text client_id FK
        text match_id FK
        text job_id FK
        text recipient_kind "employer|client|specialist"
        text recipient
        text subject
        text status "drafted|sent|failed"
        text provider_message_id
        bool approval_required
        text approved_by
        text sent_at
        text dedupe_key UK
    }

    INTERVIEW {
        text interview_id PK
        text client_id FK
        text match_id FK
        text job_id FK
        text employer_name
        text job_title
        text starts_at
        text ends_at
        text timezone
        text meet_link
        text calendar_event_id
        text attendees
        text status "scheduled|completed|cancelled"
        text dedupe_key UK
    }

    FOLLOWUP {
        text followup_id PK
        text client_id FK
        text kind "post_outreach|post_interview|interview_reminder|placement_checkin"
        text due_at
        int  days_marker "30|60|90"
        text job_id FK
        text status "pending|sent|answered|closed"
        text outcome "yes|no|waiting|placed|withdrawn"
        text dedupe_key UK
    }

    FLOWEVENT {
        text event_id PK
        text entity
        text entity_id
        text action
        text payload
        text run_id
        text created_at
    }

    TASK {
        text task_id PK
        text kind
        text title
        text detail
        text subject_ref
        text priority
        text status "open|done"
        text assignee
    }

    DOCUMENT {
        text document_id PK "cv_<fingerprint>"
        text client_id FK
        text kind "cv"
        text filename
        text path
        text sha256
        int  bytes
        text template_version
    }

    FLOWEVENT ||--o| DOCUMENT : "created by"
```

---

## 2. Fields the system depends on

These are not cosmetic. Removing them breaks a guarantee.

| Field | Why it exists | Breaks if removed |
|---|---|---|
| `Client.dedupe_key` | unique index on "is this the same human?" (email → phone → name) | duplicate clients on every re-submission |
| `Client.pipeline_stage` | governed by `crm.pipeline_stages` in config | pipeline reporting; stage guards in Flow C/F |
| `Client.consent_share_cv` + `consent_version` + `consent_at` | hard gate before any employer email | unlawful CV sharing |
| `Client.cv_document_id` + `cv_version` | proves which PDF was sent | Flow D cannot attach the right file |
| `Client.cv_fingerprint` (derived, not stored) | decides whether a CV needs regenerating | needless regeneration + duplicate emails |
| `Job.dedupe_fingerprint` | collapses the same vacancy across marketplaces | duplicate jobs and duplicate matches |
| `Match.(client_id, job_id)` composite uniqueness | one match per client per job | rescoring multiplies matches |
| `Match.status` | the human decision (`recommended` → `approved`/`declined`) | agent could self-approve |
| `Outreach.dedupe_key` | one message per (match, recipient) | double outreach on retry |
| `Interview.dedupe_key` | one event per (match, slot) | duplicate Meet links |
| `FollowUp.dedupe_key` | one check-in per (client, job, milestone) | reminder spam |
| `Task.kind` | routes the specialist console + auto-closing | approvals never close |

---

## 3. Pipeline stages

```mermaid
stateDiagram-v2
    [*] --> new_intake: Flow A creates the client
    new_intake --> cv_ready: Flow B generated a CV
    cv_ready --> matching: Flow C scored roles
    matching --> shortlisted: specialist APPROVES a match
    shortlisted --> outreach_sent: Flow D sent the outreach
    outreach_sent --> interview_scheduled: Flow E booked the Meet
    interview_scheduled --> interview_complete: interview held (Flow F)
    interview_complete --> placed: specialist CONFIRMS the placement
    placed --> [*]
    new_intake --> withdrawn: specialist
    matching --> withdrawn: specialist
```

Transitions the agent performs on its own are limited to those that are **facts**
(`cv_ready` after a CV exists, `matching` after scores exist). `shortlisted`,
`interview_complete` and `placed` are **decisions** and require
`flows.flags.auto_advance_pipeline: true` or an explicit human action. The default
is human.

---

## 4. Airtable setup (recommended free-tier path)

Create one base, nine tables, and paste the fields:

| Table | Primary field | Unique/derived fields |
|---|---|---|
| `Clients` | `Client Code` | `Dedupe Key` (unique text), `Client ID` |
| `Employers` | `Name` | `Dedupe Key` (unique) |
| `Jobs` | `Title` | `Dedupe Fingerprint` (unique) |
| `Matches` | `Job Title` | `Match ID`, plus a formula `{Client ID}&"|"&{Job ID}` used as the unique key |
| `Outreach` | `Subject` | `Dedupe Key` (unique) |
| `Interviews` | `Job Title` | `Dedupe Key` (unique) |
| `FollowUps` | `Kind` | `Dedupe Key` (unique) |
| `Tasks` | `Title` | `Task ID` |
| `FlowEvents` | `Action` | `Event ID` |

Field-by-field column names: `app/connectors/crm_airtable.py::FIELD_MAP`.

> **Airtable rate limit:** 5 requests/second per base. The connector uses the
> batch endpoints (`records[]`, 10 per call) and the retry engine treats HTTP 429
> as retryable, so a busy daily run degrades gracefully instead of failing.

### HubSpot variant

`HubSpotCRM` writes `Clients` as contacts with `jpa_*` custom properties
(created by `scripts/hubspot_setup.py`). The free tier has no custom objects, so
`Jobs`, `Matches`, `Outreach`, `Interviews` and `FollowUps` live in the attached
SQLite mirror, and every meaningful change is written back to the contact as a
note so the pipeline is visible inside HubSpot.

---

## 5. Query patterns used by the flows

```python
# identical human already on file?  (Flow A)
crm.find_client_by_key(f"email:{normalize_email(email)}")

# which matches may be re-scored?  (Flow C)
existing = {m.job_id: m for m in crm.list_matches(client_id)}
candidates = [j for j in jobs if existing.get(j.job_id, Match).status
              not in {"approved", "declined", "shared"}]

# is this client blocked from employer outreach?  (Flow D)
if cfg.get("privacy.require_consent_before_sharing") and not client.consent_share_cv:
    raise ConsentError(...)

# what does the specialist need to do next?  (Sheets Pipeline tab)
SheetsProjector._next_action(client, matches, outreach, interviews)
```
