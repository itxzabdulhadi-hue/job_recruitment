# Architecture

**Job Placement Assistant** is one orchestrated agent made of six independent,
event-driven flows. The specialist makes every placement decision; the agent
moves data, generates documents, searches the market, and schedules.

---

## 1. System view

```mermaid
flowchart LR
    subgraph SOURCES["Trigger surface"]
        FORM["Google Form<br/>client intake"]
        CRON["Scheduler<br/>daily 07:00 + hourly DLQ"]
        HUMAN["Specialist console<br/>approve / decline / book"]
        REPLY["Gmail replies<br/>yes / no / waiting"]
    end

    subgraph AGENT["Job Placement Assistant"]
        direction TB
        ORCH["Orchestrator<br/>app/flows/orchestrator.py"]
        subgraph FLOWS["Flows (independent, event-driven)"]
            A["A · Intake"]
            B["B · CV generation"]
            C["C · Job search & matching"]
            D["D · Outreach"]
            E["E · Interview scheduling"]
            F["F · Follow-up & outcomes"]
        end
        subgraph CORE["Cross-cutting core"]
            IDEM["Idempotency ledger"]
            DLQ["Dead-letter queue"]
            AUDIT["Hash-chained audit log"]
            RETRY["Retry + backoff"]
            CFG["config.yaml"]
        end
        ORCH --> FLOWS
        FLOWS --- CORE
    end

    subgraph MASTER["Master record of truth"]
        CRM[("CRM<br/>Airtable / HubSpot<br/>clients · employers · jobs · matches<br/>outreach · interviews · follow-ups")]
    end

    subgraph DERIVED["Derived, read-only"]
        SHEETS[["Google Sheets<br/>Clients · Matches · Pipeline<br/>Outcomes · AuditTrail"]]
    end

    subgraph OUT["Outbound"]
        GMAIL["Gmail<br/>drafts → sent"]
        CAL["Google Calendar<br/>+ Meet links"]
    end

    subgraph JOBS["Job marketplaces"]
        ADZ["Adzuna API"]
        JOB["Jooble API"]
        DEMO["Demo feed<br/>(offline)"]
    end

    FORM --> A
    CRON --> C
    CRON --> F
    HUMAN --> D
    HUMAN --> E
    REPLY --> F
    A --> B
    A --> C
    C --> HUMAN
    D --> GMAIL
    E --> CAL
    E --> GMAIL
    F --> GMAIL

    A -- "write first" --> CRM
    B -- "attach PDF" --> CRM
    C -- "jobs + matches" --> CRM
    D -- "outreach log" --> CRM
    E -- "interview record" --> CRM
    F -- "outcome + stage" --> CRM
    CRM -- "projection (one-way)" --> SHEETS

    C --> ADZ
    C --> JOB
    C --> DEMO
```

---

## 2. Data direction — the rule that cannot be broken

```mermaid
flowchart LR
    FORM[Google Form] -->|submission| A[Flow A]
    A -->|"1. upsert client (dedupe key)"| CRM[(CRM<br/>SOURCE OF TRUTH)]
    CRM -->|"2. project"| P[Sheets projector]
    P -->|"3. rewrite tab"| SHEETS[[Google Sheets<br/>READ ONLY]]
    SHEETS -.->|"❌ never"| CRM
```

* Every mutation enters at the CRM.
* `app/flows/sheets_sync.py` is the **only** module that writes to Sheets.
* Both Sheets connectors raise `PermanentError` unless the caller passes
  `derived=True`, so a stray write is a bug that fails loudly instead of
  silently creating a second source of truth.
* Tabs are rewritten from the CRM on every sync (clear-then-write), so stale rows
  cannot accumulate and the projection is always complete.

---

## 3. Flow DAG and hand-offs

```mermaid
sequenceDiagram
    autonumber
    participant F as Google Form
    participant A as Flow A<br/>Intake
    participant CRM as CRM (truth)
    participant B as Flow B<br/>CV
    participant C as Flow C<br/>Matching
    participant S as Google Sheets
    participant M as Gmail
    participant H as Specialist
    participant D as Flow D<br/>Outreach
    participant E as Flow E<br/>Interview
    participant FL as Flow F<br/>Follow-up

    F->>A: submission (responseId)
    A->>A: normalise + validate
    A->>CRM: find-or-create client (dedupe key)
    A->>CRM: log intake_received + consent evidence
    A->>B: client.created        %% separate run
    B->>CRM: attach CV PDF + bump version
    B->>M: email CV to client
    A->>C: client.created        %% separate run
    C->>C: query Adzuna + Jooble → normalise → dedupe → score
    C->>CRM: upsert jobs (fingerprint) + matches (client+job)
    C->>S: sync Matches + Pipeline
    C->>M: digest + approval links
    C->>H: approval task
    A->>S: sync Clients + Pipeline
    A->>M: welcome email
    A->>H: review task

    H->>D: approve match  ⚠ gates: approval → consent → CV
    D->>CRM: outreach rows (employer + client)
    D->>M: employer DRAFT w/ CV + client shortlist SENT
    D->>CRM: follow-up due in N days

    H->>E: interview requested  ⚠ gates: recorded approval → consent
    E->>E: Calendar event + Meet conference (UTC fallback if no tzdata, demo only)
    E->>M: 3 confirmations + 24h/2h reminders
    E->>CRM: interview + stage = interview_scheduled

    E->>FL: interview completed
    FL->>M: day 1 + day 7 check-ins
    FL->>CRM: outcome captured, stage PROPOSED (human confirms)
    FL->>S: Outcomes + Pipeline
```

---

## 4. Failure boundaries

Each flow runs inside `FlowRuntime` (`app/flows/base.py`), which provides four
guarantees:

| Guarantee | Mechanism | File |
|---|---|---|
| **Failures are isolated** | Every flow body is wrapped; an exception fails that run only. Flow A calls B and C through an injected dispatcher, catching their failures so a matching outage never blocks a CV. | `app/flows/base.py`, `a_intake.py` |
| **Re-runs never duplicate** | Deterministic idempotency key per `(flow, subject, event)`; `claim()` is exclusive, `completed` is final, `blocked`/`failed` keys are released so a legitimate retry can proceed. | `app/core/state.py` |
| **Nothing is silently dropped** | Failures park the payload in `dead_letter` with exponential backoff, open a high-priority task and draft a specialist email. A permanent error (bad input, no consent) is preserved on the failed run instead of retrying forever. | `flows/base.py`, `core/state.py` |
| **Every action is attributable** | Every step writes an audit entry with `run_id`, `flow`, `trigger`, `entity`, `status`, redacted PII, and a SHA-256 hash chained to the previous entry. `verify_chain()` detects tampering. | `app/core/audit.py` |

```mermaid
flowchart TD
    START([flow invoked]) --> KEY{idempotency claim}
    KEY -- "already completed" --> DUP[status: duplicate<br/>no side effects]
    KEY -- claimed --> RUN[execute flow body]
    RUN -- ok --> DONE[status: ok<br/>key completed]
    RUN -- "Blocked (gate refused)" --> BLK[status: blocked<br/>key released]
    RUN -- "PermanentError" --> PERM[status: failed<br/>task + audit, key released]
    RUN -- "other exception" --> DL[status: failed<br/>dead letter + backoff]
    DL --> REPLAY{replay worker}
    REPLAY -- success --> DONE
    REPLAY -- "attempt > 8" --> PARK[parked<br/>specialist must act]
    PERM --> NOTIFY[specialist notified]
    DL --> NOTIFY
```

---

## 5. Module map

```
app/
├── core/
│   ├── config.py      config.yaml + ${ENV} substitution + validation
│   ├── models.py      canonical entities (Client, Job, Match, …) + normalisers
│   ├── state.py       SQLite: idempotency, locks, DLQ, tasks, decisions, runs
│   ├── audit.py       hash-chained JSONL audit log + PII redaction
│   ├── errors.py      error taxonomy + retry/backoff engine
│   ├── compose.py     config-driven email composition + message keys
│   └── context.py     dependency wiring: demo ⇄ live in one place
├── connectors/        every external system behind a narrow Protocol
│   ├── forms.py       intake form spec + response normalisation + validation
│   ├── sheets.py      Google Sheets (live) + LocalSheets (offline)
│   ├── crm_sqlite.py  CRM: offline implementation + live mirror
│   ├── crm_airtable.py CRM: Airtable (recommended live)
│   ├── crm_hubspot.py  CRM: HubSpot (free tier)
│   ├── mail.py        Gmail + LocalMail (.eml)
│   ├── calendar.py    Google Calendar + Meet + LocalCalendar
│   ├── jobs.py        Adzuna / Jooble / demo + normalisation + dedupe
│   └── http.py        retrying HTTP transport
├── matching/scorer.py transparent 6-dimension scorer
├── cv/                Jinja2 template + PDF renderer
├── flows/             A–F + sheets projector + orchestrator
├── server/            specialist console (stdlib HTTP) + HTML UI
├── cli.py             every capability as a command
└── demo.py            the end-to-end test plan as an executable
```

---

## 6. Deployment shapes

| Shape | Trigger owner | Logic owner | Use when |
|---|---|---|---|
| **Local / demo** | CLI or console webhook | this repo | development, audit, demos, the test plan |
| **n8n delegated** (default) | n8n webhooks + cron | this repo | free tier, fastest to stand up, still testable |
| **n8n native** | n8n | n8n nodes | you want no server; see `n8n/native-node-map.md` |
| **Serverless** | Apps Script / Cloud Scheduler → HTTP | this repo in a container | no n8n, Google-only estate |

Because every entry point is an HTTP endpoint (`/hooks/intake`,
`/api/matches/{id}/approve`, …), the trigger layer is replaceable without
touching a line of business logic.

---

## 7. Where to go next

| Question | Doc |
|---|---|
| How do I install and configure this? | [`setup.md`](setup.md) — plus the credential checklist |
| What does each config key do? | [`config_reference.md`](config_reference.md) |
| Why is the score what it is? | [`matching_logic.md`](matching_logic.md) |
| What happens when an API breaks? | [`error_handling_and_audit.md`](error_handling_and_audit.md) |
| How is "it works" proven? | [`test_plan.md`](test_plan.md) |

### Invariants a change must not break

1. Nothing writes to Sheets except `flows/sheets_sync.py`, and it only reads the CRM.
2. No employer-facing message leaves without `privacy.require_consent_before_sharing`
   being satisfied **and** an approval (unless an operator deliberately flipped
   `flows.flags.employer_email_autosend`).
3. Every external call goes through `core.errors.call` → retry → DLQ. A flow
   function may return a failure, but may never swallow one.
4. Every state change is accompanied by an audit record carrying `flow`, `run_id`
   and the record's stable id.
5. A flow's idempotency key is derived from facts, never from wall-clock time —
   except Flow C's `:<day>` and Flow F's `:<date>`, which are *meant* to be
   once-per-period.
