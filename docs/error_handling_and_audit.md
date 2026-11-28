# Error handling, retries, dead letters and the audit trail

Spec §6 asks for four things: **retry with backoff**, **log the error**, **notify
the specialist**, and **never silently drop data**. This document shows where each
one lives and how to verify it.

---

## 1. Error taxonomy

`app/core/errors.py`

```
FlowError
├── RetryableError      transient: timeout, 408/425/429/5xx, connection reset
├── PermanentError      bad input / hard 4xx — retrying cannot help
│   ├── ValidationError   intake payload failed validation
│   └── ConsentError      tried to share a CV without consent  ⚠ hard stop
├── Blocked             a gate refused the action (no approval, no consent)
├── DuplicateRecord     idempotency guard fired; the work was already done
└── NotFound / ConfigError
```

`Blocked` is deliberately distinct from both success and failure:

* it is **not** an error to retry (no dead letter),
* it **releases** the idempotency key, because once the specialist approves the
  same call is legitimate,
* it produces `status: "blocked"` in the run record, visible in the console.

This matters: without it, one accidental "approve" click before a match was
approved would poison the key and the real approval would later be skipped as a
duplicate.

---

## 2. Retry with backoff

```yaml
runtime:
  retry:
    attempts: 4
    base_delay_ms: 400
    backoff_factor: 2.0
    max_delay_ms: 15000
    jitter: 0.2
    retry_on_status: [408, 425, 429, 500, 502, 503, 504]
```

`RetryPolicy.delay_for(n)` = `min(base × factor^(n−1), max) × (1 ± jitter)`.
Jitter matters against rate-limited APIs (Airtable: 5 req/s; Adzuna free tier) —
it stops a retry storm from synchronising.

Every external call goes through `FlowRuntime.with_retry(...)`, which:

1. retries only `RetryableError`s,
2. **audits every attempt** (`retry.<operation>`), including the exhausted one,
3. audits a `retry.<operation>.recovered` entry with the attempt count on success,
4. re-raises after the last attempt so the flow envelope can dead-letter it.

```python
sent = self.rt.with_retry(
    "gmail.send.employer_outreach",
    lambda: self.ctx.mail.send(...),
    entity="match", entity_id=match_id)
```

---

## 3. Dead-letter queue

`app/core/state.py` → `dead_letter` table.

| Column | Meaning |
|---|---|
| `payload` | the exact JSON that failed (nothing is discarded) |
| `attempts` | retry counter |
| `last_error` | the latest error string |
| `next_retry_at` | exponential backoff timestamp |
| `resolved_at` | set when a replay succeeds; `PERMANENT:` prefix when parked after N tries |

Lifecycle:

```mermaid
stateDiagram-v2
    [*] --> parked_open: flow failed (non-permanent)
    parked_open --> retried: next_retry_at reached → replay worker
    retried --> resolved: replay succeeded
    retried --> parked_open: replay failed again (attempt+1, longer backoff)
    retried --> permanently_parked: attempts > 8
    permanently_parked --> [*]: specialist fixes root cause and replays manually
```

Replay strategies:

```bash
python -m app.cli replay --limit 25          # one pass, honours next_retry_at
```

```http
POST /api/dlq/replay {"limit": 50}
```

```yaml
# n8n: scheduled-flows.workflow.json → "Every hour" → POST /api/dlq/replay
```

Permanent errors (bad input, missing consent, missing CV) are **not**
dead-lettered — they are preserved on the failed run, opened as a specialist task,
and the idempotency key is released so a corrected retry works.

---

## 4. Specialist notification

Failure never fails silently. `FlowRuntime._notify_failure` performs both of these
before returning:

1. **task** — `kind: flow_error`, priority `high`, deduplicated per run, shown at
   the top of the console's Ops tab.
2. **email** — `templates.email.specialist_error` via `Composer`, created as a
   *draft* so a mail outage cannot cascade.

```
[Flow error] C_matching failed for cl_7f9c66a536e4
Flow: C_matching
Trigger: new_client
Record: cl_7f9c66a536e4
Attempts: 4
Error: RetryableError: HTTP 503 from https://api.adzuna.com/…
Run: run_3f0a395da7eb
The payload has been parked in the dead-letter queue and will retry.
```

---

## 5. Audit trail

`app/core/audit.py` — append-only JSONL, one entry per action.

```json
{
  "ts": "2026-11-28T16:52:27.099Z",
  "action": "matching.match_created",
  "entity": "match",
  "entity_id": "m_2a70f87650dc",
  "status": "ok",
  "actor": "agent",
  "run_id": "run_93b97b744e10",
  "flow": "C_matching",
  "trigger": "new_client",
  "idempotency_key": "C_matching:cl_7f9c…:…",
  "detail": {"score": 98.0, "job_title": "Customer Service Advisor", "cert_away": false},
  "prev_hash": "…",
  "hash": "…"
}
```

Properties:

| Property | How |
|---|---|
| **Append-only** | opened `"a"`; entries are never rewritten |
| **Tamper-evident** | each entry stores `prev_hash` and its own `sha256(entry)`, forming a chain |
| **Attributable** | `run_id` + `flow` + `trigger` are injected from a thread-local context set per run |
| **PII-safe** | `phone`, `email`, `barriers_detail`, `work_history`, tokens are replaced with `«redacted»` |
| **Never fatal** | a non-serialisable detail is downgraded to a repr, so telemetry can never break a flow |

Verify:

```bash
python -m app.cli audit --tail 20       # → {"chain_valid": true, "entries": 136, …}
curl -s localhost:8080/api/health       # → {"audit_chain_valid": true, …}
```

```
$ python -m app.cli audit --tail 2
{ "chain_valid": true, "entries": 136,
  "last": [
    {"ts": "…", "action": "sheets.sync", "entity": "sheet", "entity_id": "Clients", …},
    {"ts": "…", "action": "flow.complete", "entity": "flow", "entity_id": "A_intake", …}]}
```

The full trail is also projected into the `AuditTrail` sheet tab (last 300
entries) so the specialist can see it without a terminal.

### What gets audited

| Layer | Example actions |
|---|---|
| Flow lifecycle | `flow.start`, `flow.complete`, `flow.error.<flow>`, `flow.blocked`, `flow.duplicate_skipped` |
| Steps | `step.<name>.start`, `step.<name>.ok`, `step.<name>.error` |
| External calls | `retry.jobapi.adzuna`, `retry.gmail.send.match_alert`, `matching.source_error` |
| CRM | `crm.client.create`, `crm.client.merge`, `crm_interview`, `pipeline.advanced` |
| Documents | `cv.generated`, `cv.skip_unchanged` |
| Human decisions | `approval.match_approved`, `approval.match_declined`, `approval.cv_prepared`, `approval.blocked_no_consent` |
| Privacy | `outreach.blocked_no_consent`, `followup.outcome_recorded` |
| Projection | `sheets.sync` per tab |

---

## 6. Failure modes and their behaviour

| Failure | Behaviour | Where |
|---|---|---|
| Google Form malformed / missing fields | submission rejected, raw answers stored on a high-priority task, no client created | `flows/a_intake.py` |
| CRM write fails | flow fails, payload dead-lettered, key released, specialist notified | `flows/base.py` |
| Sheets write fails | flow records the error and continues — Sheets is derived, not critical | `flows/sheets_sync.py` |
| Marketplace 5xx | retried; if it stays down that source returns empty and the run continues | `flows/c_matching.py` |
| Gmail fails on the CV email | the CV is still stored and attached; task opened to resend | `flows/b_cv.py` |
| Calendar fails | interview row is **not** written (no phantom booking); dead-lettered | `flows/e_interview.py` |
| Confirmation email fails | event and Meet link are kept; task opened per recipient | `flows/e_interview.py` |
| Duplicate webhook delivery | `status: duplicate`, zero side effects | `flows/base.py` |
| Two workers, same key | SQLite claim is exclusive; second worker gets `duplicate` | `core/state.py` |
| Process crash mid-flow | key stays `in_progress`; after `idempotency_ttl_seconds` the next run reclaims it | `core/state.py` |
| Consent missing | `ConsentError`, no mail, task opened, key released | `flows/d_outreach.py` |
| Employer has no contact email | nothing sent, `missing_employer_contact` task opened | `flows/d_outreach.py` |
| Config invalid (weights ≠ 1.0, missing flags) | process refuses to start with a precise message | `core/config.py` |

---

## 7. Verifying it yourself

```bash
# unit + integration coverage of the above
pytest tests/test_resilience.py -v

# provoke a real failure and watch it park
python -m app.cli cv --client does-not-exist
python -m app.cli status --brief      # → dead_letters_open: 1, tasks: flow_error
python -m app.cli replay

# audit chain
python -m app.cli audit --tail 5
```
