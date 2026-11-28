# Configuration reference

Everything the operator may want to change lives in **`config/config.yaml`**.
Secrets come **only** from the environment (`${VAR}` substitution); nothing in
`app/` hardcodes copy, thresholds, keys or template paths.

```
config/config.yaml     ← behaviour, thresholds, copy, table names
.env                   ← secrets + deployment-specific values (gitignored)
```

`${VAR}` is substituted at load time; `${VAR:-default}` supplies a fallback. A
`${VAR}` with **no** default raises `ConfigError` when unset, which is how live
mode fails fast instead of half-working.

Load path: `app.core.config.load()` → `validate()` → `ConfigError` with every
problem listed at once.

```bash
python -m app.cli init          # loads + validates + reports the effective config
```

---

## 1. `app.*`

| Key | Default | Meaning | Change it when |
|---|---|---|---|
| `app.name` | `Job Placement Assistant` | Product name in emails/console | white-labelling |
| `app.specialist_name` | `Dana Whitfield` | Signature on every outbound email and the console header | your specialist |
| `app.specialist_email` | `${SPECIALIST_EMAIL}` | Alert recipient; also the "Reply-To" | live deployment |
| `app.organisation` | `Northside Placement Desk` | Signature block | yours |
| `app.timezone` | `Europe/London` | IANA zone for interview times, "day" boundaries, follow-up due dates | not UK |
| `app.public_base_url` | `${PUBLIC_BASE_URL}` | Prefix for approval links inside emails | behind HTTPS |
| `app.data_dir` | `${DATA_DIR:-runtime}` | Where state, CVs, mail, sheets snapshots live | multiple environments |
| `app.mode` | `${APP_MODE:-demo}` | `demo` = offline; `live` = real connectors | going live |

> ⚠ **`demo` is the default on purpose.** It exercises every flow with zero
> credentials. A missing API key in `demo` degrades to the fixture; a missing key
> in `live` is an error.

---

## 2. `runtime.*`

| Key | Default | Meaning |
|---|---|---|
| `runtime.database` | `runtime/state.sqlite3` | Idempotency ledger, locks, DLQ, task queue, run log |
| `runtime.audit_log` | `runtime/audit.jsonl` | Hash-chained audit trail |
| `runtime.retry.attempts` | `4` | Total tries per external call |
| `runtime.retry.base_delay_ms` | `400` | First backoff |
| `runtime.retry.backoff_factor` | `2.0` | Multiplier (400 → 800 → 1600 …) |
| `runtime.retry.max_delay_ms` | `15000` | Cap |
| `runtime.retry.jitter` | `0.2` | ±20 % randomisation so retries don't synchronise |
| `runtime.retry.retry_on_status` | `[408,425,429,500,502,503,504]` | HTTP codes treated as retryable |
| `runtime.idempotency_ttl_seconds` | `900` | How long an in-flight lock survives a crashed process |

`retry_on_status` is read by `app/connectors/http.py`; any other 4xx becomes a
`PermanentError` and goes straight to the dead-letter queue (see
`docs/error_handling_and_audit.md`).

Tuning guidance: keep `attempts ≤ 5`; at 400 ms and 2× you exhaust ~12 s before
the fourth failure, which fits inside Adzuna's and Airtable's client timeouts.

---

## 3. `crm.*` — the single source of truth

| Key | Default | Meaning |
|---|---|---|
| `crm.provider` | `${CRM_PROVIDER:-airtable}` | `airtable` \| `hubspot` \| `demo` |
| `crm.base_id` | `${AIRTABLE_BASE_ID}` | Airtable base |
| `crm.api_key` | `${AIRTABLE_API_KEY}` | Airtable personal access token |
| `crm.hubspot_token` | `${HUBSPOT_TOKEN}` | HubSpot private app token |
| `crm.tables.*` | `Clients`, `Employers`, … | Table names; the same names become Sheets tabs |
| `crm.pipeline_stages` | 9 stages | Canonical stage list; validated non-empty |

The table names are load-bearing: rename `crm.tables.matches` and the Airtable
connector, the SQLite mirror and the Sheets projector all follow. The Sheets tab
names are separate (`google.sheets.tabs`) because the reporting view deliberately
uses different, narrower tabs.

`crm.pipeline_stages` order matters — `crm_sqlite._merge_status()` only ever
moves a record **forward** in this list, so a replayed intake can never drag a
`placed` client back to `cv_ready`.

---

## 4. `google.*`

### 4.1 Auth

| Key | Meaning |
|---|---|
| `google.service_account_json` | Path to a service-account key (or inline JSON). Workspace-only; needs domain-wide delegation |
| `google.oauth_client_id` / `_secret` / `_refresh_token` | OAuth alternative; works for personal Gmail. Mint with `scripts/google_oauth.py` |
| `google.delegated_user` | The mailbox the agent acts as |
| `google.scopes` | The six scopes requested; must match what's authorised in Admin console |

If both auth methods are present, the service account wins. If neither is, live
mode raises at first Google call — demo mode never touches it.

### 4.2 Forms

| Key | Default | Meaning |
|---|---|---|
| `google.forms.intake_form_id` | `${INTAKE_FORM_ID}` | The live form |
| `google.forms.intake_form_url` | `${INTAKE_FORM_URL}` | Used in emails / QR codes |
| `google.forms.field_map_path` | `app/connectors/forms_spec.json` | Question-title → field map; regenerated by `python -m app.connectors.forms --json > …` |

Question titles are matched **case- and punctuation-insensitively**, so a stray
colon in the live form doesn't break intake. Unknown answers are preserved in
`extra` rather than dropped.

### 4.3 Sheets (derived view)

| Key | Default | Meaning |
|---|---|---|
| `google.sheets.spreadsheet_id` | `${SYNC_SPREADSHEET_ID}` | The **reporting** spreadsheet — not the form's response sheet |
| `google.sheets.tabs.*` | Clients/Matches/Pipeline/Outcomes/AuditTrail | Tab names |
| `google.sheets.protected` | `true` | Applies editor protection to synced tabs after write |
| `google.sheets.batch_size` | `200` | Rows per `values.batchUpdate` call |

> ⚠ `batch_size` × 5 tabs must stay under the per-user write quota you have.
> 200 is safe on the free 60-writes/minute budget with `daily` running once.

### 4.4 Gmail

| Key | Default | Meaning |
|---|---|---|
| `google.gmail.sender` | `${GMAIL_SENDER}` | `From:` address; must equal `delegated_user` |
| `google.gmail.draft_by_default` | `true` | Compose as draft instead of sending |

Flow D's employer email is **always** a draft unless
`flows.flags.employer_email_autosend` is true; `draft_by_default` covers
everything else the operator may want to review first.

### 4.5 Calendar

| Key | Default | Meaning |
|---|---|---|
| `google.calendar.calendar_id` | `${CALENDAR_ID:-primary}` | Target calendar |
| `google.calendar.interview_duration_minutes` | `45` | Event length |
| `google.calendar.buffer_minutes` | `15` | Gap enforced around existing events when proposing slots |
| `google.calendar.reminder_minutes` | `[1440, 60]` | Popup reminders (1 day, 1 hour) |
| `google.calendar.conference` | `hangoutsMeet` | Provider; gives the automatic Meet link |

---

## 5. `job_apis.*`

| Key | Default | Meaning |
|---|---|---|
| `job_apis.adzuna.enabled` | `true` | Master switch |
| `job_apis.adzuna.base_url` | `https://api.adzuna.com/v1/api/jobs` | Regional endpoint base |
| `job_apis.adzuna.country` | `${ADZUNA_COUNTRY:-gb}` | `gb`, `us`, `de`, `fr`, … |
| `job_apis.adzuna.results_per_page` | `50` | Adzuna max is 50 |
| `job_apis.adzuna.max_pages` | `2` | Pages per query; 2 = 100 results |
| `job_apis.jooble.enabled` | `true` | Master switch |
| `job_apis.jooble.base_url` | `https://jooble.org/api` | Key is appended as a path segment |
| `job_apis.jooble.results_per_page` | `50` | Jooble caps at 20 per page *per query*; the connector paginates |
| `job_apis.demo_feed.enabled` | `true` | Synthetic feed for demo |
| `job_apis.demo_feed.fixture` | `tests/fixtures/jobs_demo.json` | 12 deterministic vacancies |
| `job_apis.request.timeout_seconds` | `15` | Per HTTP call |
| `job_apis.request.user_agent` | `…/1.0 (+specialist ops)` | Sent to both APIs |

`enabled: false` skips the source entirely. A source whose key is missing is
skipped with an audit line `job_source.skipped` — matching still runs with what's
left, so one dead marketplace never blanks the shortlist.

### Dedupe

| Key | Default | Meaning |
|---|---|---|
| `normalization.dedupe.title_fuzzy_threshold` | `0.86` | `SequenceMatcher` ratio for "same title" |
| `normalization.dedupe.distance_km_max` | `25` | Locations closer than this are the same place |
| `normalization.dedupe.salary_tolerance_pct` | `0.02` | Bands within 2 % are the same |
| `normalization.dedupe.key_fields` | employer/title/city | Fields that must all match |

The canonical cross-source key is `stable_hash(employer, title_key, city, 16)`.
Lowering `title_fuzzy_threshold` merges near-duplicate *different* jobs — raise it
if you see suspiciously few matches. See `docs/job_api_schema.md` §5.

---

## 6. `matching.*`

### Weights — must sum to 1.0

| Dimension | Default |
|---|---|
| `skills` | 0.35 |
| `location` | 0.15 |
| `schedule` | 0.15 |
| `certifications` | 0.15 |
| `salary` | 0.10 |
| `language` | 0.10 |

`validate()` rejects any other total with a precise message. Rationale for the
current split and per-dimension curves: `docs/matching_logic.md`.

### Thresholds

| Key | Default | Effect |
|---|---|---|
| `min_score_to_store` | `35` | Below this a match isn't persisted (saves CRM rows + Sheets noise) |
| `min_score_to_alert` | `60` | Below this it isn't in the specialist digest |
| `min_score_auto_shortlist` | `78` | Above this the client moves to `shortlisted` — still needs approval to send |
| `certification_gap_band` | `20` | If adding one cert would lift the score by ≤ 20 points, flag "1 certification away" |

The three thresholds must be ordered `store ≤ alert ≤ shortlist`; the scorer
doesn't enforce it but Flow C behaves oddly otherwise (nothing to digest above
the store floor).

### Other

| Key | Default | Meaning |
|---|---|---|
| `commute.max_commute_minutes` | `60` | Beyond this, location scores 0 |
| `commute.preferred_commute_minutes` | `35` | Full marks inside this |
| `commute.transport_modes` | car, bus, train, tram, bike, walk | Rewards overlap with the client's stated transport |
| `skills.synonyms` | ~10 groups | Abbreviation/near-miss expansion used by both extraction and scoring |
| `salary.tolerance_pct` | `0.12` | Gap tolerated before the salary dimension decays |
| `language.required_language_penalty` | `25` | Points lost if the job demands a language the client doesn't list |
| `rounding` | `1` | Decimals in the published score |

Add a synonym group rather than editing the scorer when the market uses a term
your clients write differently ("counterbalance" → "forklift").

---

## 7. `flows.*`

### Per-flow switches

| Key | Default | Meaning |
|---|---|---|
| `A_intake.enabled` | `true` | |
| `A_intake.send_welcome_email` | `true` | Turn off while testing copy |
| `A_intake.create_specialist_task` | `true` | Adds a review task |
| `B_cv.template` | `app/cv/templates/cv.html.j2` | Jinja template path |
| `B_cv.issuer` | `Job Placement Assistant` | PDF author metadata |
| `B_cv.include_photo` | `false` | Off deliberately — photos invite bias and break ATS parsing |
| `B_cv.max_bullet_words` | `28` | Truncation guard for generated bullets |
| `C_matching.alert_channel` | `email` | `email` \| `task` \| `both` |
| `C_matching.top_n_per_client` | `8` | Digest size |
| `C_matching.store_matches_in_sheets` | `true` | Project matches to the Matches tab |
| `D_outreach.followup_days` | `[3, 7]` | Chase-up reminders after submission |
| `D_outreach.attach_cv` | `true` | Employer email carries the PDF |
| `E_interview.send_confirmations` | `true` | |
| `E_interview.reminder_hours_before` | `[24, 2]` | Reminder mails |
| `F_followup.post_interview_days` | `[1, 7]` | Client check-ins after an interview |
| `F_followup.placement_checkin_days` | `[30, 60, 90]` | Placement check-ins |

### Safety flags — read this before changing

| Flag | Default | Effect when `true` |
|---|---|---|
| `flows.flags.employer_email_autosend` | **`false`** | Employer submissions are sent without a human click. Only do this after the copy is proven. |
| `flows.flags.auto_advance_pipeline` | **`false`** | The agent may move a client to `placed`. This violates the spec's "no autonomous placement decisions". |
| `flows.flags.allow_auto_shortlist` | `true` | A high-scoring match can move a client to `shortlisted` (a *fact*, not a decision — nothing is sent) |

`validate()` refuses to load without the first two keys present, even when
`false`: their **existence** is the audit trail that the gate was considered.

Relationship to `privacy.require_consent_before_sharing`:

```
consent on file? ──no──► Flow D raises ConsentError, task opened, nothing sent
       │yes
       ▼
employer_email_autosend? ──false──► draft + approval link (default)
       │true
       ▼
send
```

`require_consent_before_sharing` is checked **outside** that branch, so no flag
combination can bypass it.

---

## 8. `templates.email.*`

| Key | Trigger | Recipient |
|---|---|---|
| `welcome_client` | Flow A | client |
| `cv_ready_client` | Flow B | client |
| `shortlist_client` | Flow C / D | client |
| `employer_outreach` | Flow D | employer |
| `interview_confirmation` | Flow E | all participants |
| `interview_reminder` | Flow E / F | all participants |
| `specialist_match_alert` | Flow C | specialist |
| `specialist_error` | any failure | specialist |
| `checkin_client` | Flow F (post-interview) | client |
| `checkin_employer` | Flow F (post-interview) | employer |
| `placement_checkin` | Flow F (30/60/90) | client |

Each is `{subject, body}` rendered with Jinja2 (`SandboxedEnvironment` +
`StrictUndefined`) by `app/core/compose.py`.

An unknown template name raises `ConfigError`. A placeholder that the flow context
doesn't supply raises `PermanentError` naming the template and the missing
variable — deliberate, so a typo can never quietly produce an email with a blank
where the client's name should be. The message goes to the DLQ; the specialist
mail explains which template to fix.

The placeholders each builder supplies are visible in the `Composer` methods
(`base_context()` gives `specialist_name`, `specialist_email`, `organisation`,
`timezone`, `consent_text_version`; the rest are added per builder). Only edit
`body`/`subject` unless you're also changing a flow.

---

## 9. `employers.*`

| Key | Meaning |
|---|---|
| `employers.directory` | employer name → HR email. Case-insensitive |
| `employers.default_greeting` | Fallback for "Hi {{employer_greeting}}" when no contact name is known |

The CRM `Employers` table **wins** over this file when both have a row for the
same employer. If neither has a contact, Flow D does not guess: it blocks, opens
a task ("find a contact for Bright Logistics"), and the match stays approved.

---

## 10. `privacy.*`

| Key | Default | Meaning |
|---|---|---|
| `require_consent_before_sharing` | `true` | Hard gate before any CV leaves the building |
| `consent_text_version` | `2026-01-v1` | Stored per client; changing it flags re-consent |
| `retention_days.rejected_matches` | `180` | When declined matches are purged |
| `retention_days.closed_clients` | `730` | When a closed client's PII is purged |
| `pii_fields_redacted_in_audit` | phone, email, DOB, address | Replaced with `«redacted»` in `audit.jsonl` |
| `redact_in_sheets` | `[barriers_detail]` | Never projected to Sheets |

> ⚠ Two fields never reach the reporting spreadsheet at all: `barriers_detail` and
> `accommodations`. They're in the CRM (need-to-know) and redacted in the audit
> trail. This is a code-level rule in `flows/sheets_sync.py`, not a config option.

---

## 11. Change recipes

**New email copy** — edit `templates.email.<name>.body`; nothing else. Templates
are read per send, so no restart is needed in `serve` mode.

**Different score balance** — change two weights so the total stays 1.0;
`min_score_auto_shortlist` may need re-tuning, and old stored matches keep their
score (they're not recomputed — the score is snapshotted with its reasons).

**Add a marketplace** — implement `JobSource` in `app/connectors/jobs.py`
(`search() → list[dict]`, then `normalize_*` + `to_job`), register it in
`app/core/context.py:build_jobs` (where `AdzunaSource`, `JoobleSource` and
`DemoJobSource` are constructed), and add a `job_apis.<name>` block. Normalization
and dedupe are shared, so no other change is needed. Indeed and LinkedIn have no
public feed API — do not add them.

**Different CRM** — implement `CRMConnector` (`app/connectors/base.py`), wire it
in `app/core/context.py:build_crm()`. Flows and Sheets are unaffected.

**Different CV layout** — edit `app/cv/templates/cv.html.j2` (print CSS only,
no flexbox — xhtml2pdf doesn't support it) or point `flows.B_cv.template`
elsewhere. Keep text single-column and selectable for ATS parsing.

**Different specialist** — `app.specialist_name`, `app.specialist_email`,
`google.delegated_user`, `google.gmail.sender`.
