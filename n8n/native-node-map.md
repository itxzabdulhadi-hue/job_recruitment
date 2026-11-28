# Native n8n node map (no agent API)

Use this if you want every hop visible as a first-class n8n node instead of
delegating to the agent's HTTP API. The agent's Python code remains the reference
implementation — the invariants marked **⚠ invariant** must be reproduced in n8n
or the system loses its guarantees.

> Node names below are exactly what appears on the canvas in the JSON files; the
> native variants are documented here because they need credentials in your n8n.

---

## Flow A — New client intake

```
[Google Sheets Trigger: Form Responses 1]  ── or ──  [Webhook: jpa-intake]
        │
        ├─ [Code: Map form row to answers]        ← canonical q_* shape
        ├─ [Code: Validate]                       ⚠ required fields + email/phone
        ├─ [Airtable: Search records]  (Clients where Dedupe Key = email:<email>)
        │      ├─ found   → [Airtable: Update record]
        │      └─ empty   → [Airtable: Create record]
        ├─ [Airtable: Create record]  (FlowEvents: intake_received)
        ├─ [IF: consent = true]  ──false─→ [Airtable: Create record] (Tasks: consent_missing)
        │
        ├─ [Execute Workflow: Flow B — CV]         ⚠ separate execution
        ├─ [Execute Workflow: Flow C — Matching]   ⚠ separate execution
        ├─ [Google Sheets: Clear + Append]         ⚠ derived view only, never a source
        ├─ [Gmail: Send]  (welcome_client template)
        └─ [Airtable: Create record] (Tasks: review_new_client)
```

**⚠ invariant — one record per human.** The n8n `Airtable: Search records` node
must filter on `Dedupe Key` (`email:<normalised email>`, falling back to
`phone:<digits>`), and the Airtable field must be a *unique* text field or a
formula on a unique primary key. Without that, a re-delivered form response
creates a duplicate, which is exactly the failure mode the spec forbids.

**⚠ invariant — CRM first, Sheets second.** The Sheets nodes may only run *after*
the Airtable nodes, and the sheet must be cleared (`Google Sheets: Delete Rows` or
`Clear`) before appending, so it mirrors rather than accumulates.

---

## Flow B — CV generation

```
[Execute Workflow Trigger]
      ├─ [Airtable: Search] Clients (Client ID = …)
      ├─ [IF: CV Fingerprint changed]  ⚠ skip when unchanged
      ├─ [Code: Build HTML]             ← template from config, barriers excluded ⚠
      ├─ [HTTP Request: POST html-to-pdf service]  → binary
      │     (self-hosted Gotenberg: https://gotenberg.dev — free)
      ├─ [Airtable: Update record] Clients (CV Document ID, CV Version += 1)
      ├─ [Gmail: Send with attachment]  (cv_ready_client template)
      └─ [Airtable: Create record] FlowEvents (cv_generated)
```

**⚠ invariant — confidential fields never render.** `barriers` and
`accommodations` must not appear in the HTML node. In this repo that is enforced
by the template context; in n8n, keep them out of the `Code: Build HTML` node.

**⚠ invariant — idempotent.** Gate on `CV Fingerprint` (a hash of the CV-relevant
fields). n8n will happily re-render and re-email on every trigger otherwise.

---

## Flow C — Job search & matching

```
[Schedule Trigger 07:00] ─┬─ [Airtable: List] Clients (stage ≠ placed/withdrawn)
[Execute Workflow]        │
        ├─ [Split In Batches: 1 client]
        ├─ [HTTP Request: Adzuna]   GET api.adzuna.com/v1/api/jobs/gb/search/1
        ├─ [HTTP Request: Jooble]   POST jooble.org/api/{key}
        ├─ [Code: Normalise]        → one schema (see docs/job_api_schema.md)
        ├─ [Code: Dedupe]           ⚠ fingerprint + fuzzy title + place + salary
        ├─ [Code: Score]            ⚠ weights from config, reasons + gaps
        ├─ [Airtable: Upsert] Jobs (dedupe fingerprint as the key)
        ├─ [Airtable: Upsert] Matches (Client ID + Job ID as the key) ⚠
        ├─ [Google Sheets: sync] Matches tab
        └─ [Gmail: Send] specialist_match_alert (digest + approval link)
```

**⚠ invariant — recommendations only.** No node in this flow may set
`Matches.Status = approved`. Only the specialist's approval action (Flow D) does.

---

## Flow D — Outreach

```
[Webhook: jpa-approve] or [Airtable Trigger: Status → approved]
        ├─ [Airtable: Search] Clients → check Consent Share CV ⚠ hard stop
        ├─ [IF: consent true] ─false→ [Gmail: Send] consent_blocked alert, STOP
        ├─ [Google Drive: Download] CV PDF
        ├─ [Gmail: Create Draft] employer_outreach  ⚠ draft unless flag set
        ├─ [Gmail: Send] shortlist_client
        ├─ [Airtable: Create record] Outreach ×2 (dedupe key = match+recipient) ⚠
        ├─ [Airtable: Create record] FollowUps (due = today + followup_days[0])
        └─ [Google Sheets: sync] Matches/Pipeline
```

---

## Flow E — Interview scheduling

```
[Webhook: jpa-interview]
        ├─ [Google Calendar: Create Event]
        │     conferenceData.createRequest.conferenceSolutionKey.type = hangoutsMeet ⚠
        ├─ [Code: Extract Meet link]  conferenceData.entryPoints[video].uri
        ├─ [Google Calendar: Add attendees]  client + employer + specialist
        ├─ [Gmail: Send ×3] interview_confirmation
        ├─ [Airtable: Create record] Interviews (dedupe key = match + slot) ⚠
        ├─ [Airtable: Update] Clients (stage = interview_scheduled)
        └─ [Airtable: Create record] FollowUps ×2 (24h / 2h reminders)
```

The Meet link only exists if you pass `conferenceDataVersion=1` **and** the
`createRequest` block; a plain event has no link.

---

## Flow F — Follow-up & outcomes

```
[Schedule Trigger 07:00]
        ├─ [Airtable: List] FollowUps where Status = pending ⚠ due only
        ├─ [Split In Batches]
        ├─ [Gmail: Send] checkin_client / checkin_employer / placement_checkin
        ├─ [Airtable: Update] FollowUp (Status = sent, sent_at)
        └─ [Google Sheets: sync] Outcomes + Pipeline
[Gmail Trigger: replies] → [Code: classify yes/no/waiting] → [Airtable: Update]
        └─ [IF: outcome = yes] → [Airtable: Update] stage ⚠ only if
                                  flows.flags.auto_advance_pipeline
                                 else [Airtable: Create] Tasks confirm_stage_change
```

---

## Error handling pattern (every workflow)

Wrap each external call in n8n's own settings rather than adding nodes:

* **Settings → Error Workflow** → `JPA — error handler` (Slack/email the specialist).
* **Node settings → Retry On Fail** = 3, **Wait Between Tries** = 2000 ms,
  **Max Tries** = 3 for every HTTP/Airtable/Gmail node.
* **Node settings → Continue On Fail** only on the *Sheets projection* nodes —
  never on CRM writes.
* Put the raw payload on the failed branch: `[Item Lists] → [Airtable: Create]
  DeadLetter` so nothing is silently dropped.

The Python implementation ships all of this in `app/core/errors.py` (backoff +
jitter) and `app/core/state.py` (dead-letter queue with exponential retry and
parking after N attempts).
