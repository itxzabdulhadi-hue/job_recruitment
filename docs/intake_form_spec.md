# Intake form specification

Source of truth for the form is code: `app/connectors/forms.py` → `FORM_SPEC`
(18 questions, 6 sections). Everything else — the Google Forms API payload, the
response mapper, the validation, this document — is generated from it.

```bash
# inspect the spec
python -m app.connectors.forms --json

# print the Google Forms API create/batchUpdate payload
python -m app.connectors.forms --spec

# regenerate the HTML preview below
python -m app.connectors.forms --html > docs/intake_form.html
```

> **Security note:** Google Forms does **not** encrypt responses at rest beyond
> Workspace defaults, and the response Sheet is readable by anyone with edit
> access. Question 5 asks about health/caring barriers. Either (a) restrict the
> response Sheet to the specialist only, or (b) replace that question with a
> phone-call prompt. The agent never writes `barriers` to Sheets or to the CV.

---

## Field table

Legend: **R** = required · **CV** = part of the CV-relevant subset (drives Flow B)
· **PII** = redacted in the audit trail / masked in Sheets.

| # | Canonical key | Section | Question text | Type | R | CV | PII | Used by |
|---|---|---|---|---|---|---|---|---|
| 1 | `full_name` | 1. About you | Full name | short | ✓ | ✓ | ✓ | CV, CRM |
| 2 | `email` | 1. About you | Email address | short | ✓ |  | ✓ | dedupe key, Gmail |
| 3 | `phone` | 1. About you | Phone number | short | ✓ |  | ✓ | dedupe fallback |
| 4 | `location` | 1. About you | Town / city you live in | short | ✓ | ✓ |  | commute score, job search |
| 5 | `postcode` | 1. About you | Postcode (first part is fine) | short |  |  | ✓ | commute estimate |
| 6 | `languages` | 1. About you | Languages you speak | checkboxes |  | ✓ |  | language score |
| 7 | `work_history` | 2. Experience | Work history — one job per line: Job title \| Employer \| Dates \| What you did | paragraph | ✓ | ✓ | ✓ | CV experience section |
| 8 | `skills` | 2. Experience | Skills (comma separated) | short | ✓ | ✓ |  | skills score, job search |
| 9 | `certifications` | 2. Experience | Certifications / licences (comma separated) | short |  | ✓ |  | certification score, "1 cert away" |
| 10 | `availability` | 3. Availability | When can you start? | choice | ✓ | ✓ |  | schedule score, outreach copy |
| 11 | `schedule_constraints` | 3. Availability | Schedule constraints | checkboxes |  | ✓ |  | schedule score (conflict detection) |
| 12 | `transport` | 3. Availability | How would you get to work? | checkboxes |  | ✓ |  | commute feasibility |
| 13 | `max_commute_minutes` | 3. Availability | Longest acceptable commute (minutes) | scale |  |  |  | location score ceiling |
| 14 | `preferred_job_types` | 4. What you want | What kind of work are you looking for? | checkboxes | ✓ | ✓ |  | job search query |
| 15 | `salary_expectation` | 4. What you want | Annual salary expectation (numbers only, GBP) | short |  | ✓ |  | salary score |
| 16 | `barriers` | 5. Support | Is there anything that makes finding work harder? | paragraph |  |  | ✓ | specialist only — **never** CV/Sheets |
| 17 | `accommodations` | 5. Support | Any adjustments an employer should know about? | paragraph |  |  | ✓ | specialist only — **never** CV |
| 18 | `consent_share_cv` | 6. Consent | I agree that Job Placement Assistant may share my CV with employers… | choice (Yes/No) | ✓ |  |  | **hard gate** for employer outreach |

## Option sets (exact wording matters — the matcher compares these strings)

| Field | Options |
|---|---|
| `availability` | Immediately · Within 2 weeks · Within 1 month · Over 1 month |
| `schedule_constraints` | Weekdays only · Weekends only · Nights · Early starts (before 8am) · School hours only · No Sundays · No nights · Part-time only · Full-time only |
| `transport` | Own car · Bus · Train · Tram · Bicycle · Walk · Need help with transport |
| `max_commute_minutes` | 15 / 30 / 45 / 60 / 90 (scale) |
| `preferred_job_types` | Warehouse / logistics · Retail · Customer service · Cleaning · Hospitality · Care work · Administration · Driving · Construction · Manufacturing · Any |
| `languages` | English · Urdu · Punjabi · Polish · Romanian · Arabic · Spanish · Portuguese · Bengali · Igbo · Yoruba · Somali · Hindi · Other |
| `consent_share_cv` | Yes, I agree · No, not yet |

`Early starts`, `No nights` and `Full-time only` are literal because the schedule
scorer maps those strings to shift-pattern conflicts. Changing the wording without
changing `app/matching/scorer.py` silently breaks conflict detection — the
`--spec` output and `tests/test_connectors.py::test_google_form_payload_is_api_shaped`
catch drift.

---

## Consent wording (versioned)

`privacy.consent_text_version` in `config/config.yaml` is stamped onto every client
record at consent time, so you can prove *which* wording a client agreed to.

> **2026-01-v1**
> I agree that Job Placement Assistant may share my CV with employers for roles I
> am being put forward for. I can withdraw this at any time by replying to any
> email.

Changing this text **must** bump the version. Existing clients keep their old
version stamp; the agent re-prompts on the next intake submission.

---

## Response mapping

`GoogleFormNormalizer.normalize_submission()` accepts three shapes:

1. **Google Forms API** — `{"answers": {"<questionId>": {"textAnswers": …}}}`
   Question IDs are deterministic (`q_<field>`), so mapping survives form edits.
2. **Label-keyed** — `{"Email address": "…"}` (n8n Sheets trigger, CSV import).
3. **Canonical** — `{"full_name": "…"}` (API clients, tests).

Unknown questions are **not** discarded: they are returned under `_unmapped` and
flagged in `_flags`, so a newly added form question shows up as a warning instead
of disappearing.

## Validation rules (`validate_intake`)

| Rule | Result |
|---|---|
| Required field empty | reject → `intake_rejected` task with the exact missing labels |
| Consent question absent | reject (the question must be answered; "No" is valid) |
| Email fails RFC-ish regex | reject |
| Phone has < 9 digits after normalisation | reject |
| Unknown choice/checkbox option | warning (kept in data) |
| No parseable skills | warning ("matching quality will be low") |
| Salary < 1 000 | warning ("annual?") |
| Unmapped question | warning |

Rejections **never** destroy the submission: the raw answers are stored on the
specialist task so the human can fix and resubmit.

## Pre-fill / helper text (copy deck)

* `work_history` — *Example: Warehouse Operative | Bright Logistics | 2019–2023 |
  Picked and packed orders, ran stock checks, used a counterbalance truck.*
* `skills` — *e.g. forklift, stock control, customer service, Excel*
* `certifications` — *e.g. Counterbalance forklift, First aid, DBS, CSCS, HGV Class 2*
* `postcode` — *Used for commute estimates only.*
* `barriers` — *Optional. e.g. gaps in employment, caring responsibilities,
  health. Confidential — never shared with employers.*
* `accommodations` — *Optional. e.g. wheelchair access, flexible hours, quiet
  workspace.*
* consent — *Required before we can send your CV anywhere.*

## Creating the live form

```bash
# 1. print the payload
python -m app.connectors.forms --spec > /tmp/form.json

# 2. create it (needs forms.body scope)
curl -s -X POST https://forms.googleapis.com/v1/forms \
  -H "Authorization: Bearer $GOOGLE_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"info":{"title":"Job Placement Assistant — Client Intake"}}'
# → note the formId

# 3. push the questions
curl -s -X POST "https://forms.googleapis.com/v1/forms/$FORM_ID:batchUpdate" \
  -H "Authorization: Bearer $GOOGLE_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"requests\": $(python -c "
import json;d=json.load(open('/tmp/form.json'));print(json.dumps([{'createItem':{'item':i,'location':{'index':n}}} for n,i in enumerate(d['form']['items'])]))")}"

# 4. link responses to a sheet, then point the agent at it
#    INTAKE_FORM_ID=<formId>  SYNC_SPREADSHEET_ID=<sheet>
```
