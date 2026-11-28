# Job matching logic

The agent **scores and recommends**. It never decides suitability, never
shortlists, and never contacts an employer without a recorded human decision.

## 1. Scoring function

```
score = Σ (dimension_score × weight)          for the six dimensions below
      0 ≤ dimension_score ≤ 100  ·  0 ≤ score ≤ 100
      Σ weights = 1.0  (validated at config load — a bad config refuses to start)
```

```yaml
matching:
  weights:
    skills: 0.35      # can they do the job
    location: 0.15    # can they get there
    schedule: 0.15    # can they work those hours
    certifications: 0.15
    salary: 0.10
    language: 0.10
```

## 2. Dimension rules

### Skills — 35 %

```
coverage = matched_required_skills / required_skills
score    = coverage × 100      (+0.4 × partial credit for adjacent experience)
```

* Matching is synonym-aware (config `matching.skills.synonyms`), so `forklift` ≡
  `reach truck` ≡ `counterbalance`, and `excel` ≡ `spreadsheets`.
* "Required" respects negation and soft language (see `job_api_schema.md` §1).
* Missing skills are emitted as explicit gaps: `no evidence of 'quality control'`.
* If the advert lists no extractable skills, the dimension returns a neutral 45
  with a gap telling the specialist to verify with the employer — never a silent
  100.

### Location / commute — 15 %

Estimated from city-centroid haversine (or postcode district) × 1.6 travel factor
+ 8 min, then scored against the client's own `max_commute_minutes`
(default 60) and `matching.commute.preferred_commute_minutes` (35):

| Commute | No car | Own car |
|---|---|---|
| ≤ preferred | 92 | 100 |
| ≤ limit | 70 | 80 |
| > limit | `max(0, 60 − (over × 1.5))` | same |
| unknown | 55 + gap "confirm with client" | same |

An unanswered transport question is itself a gap — the agent never assumes.

### Schedule — 15 %

Two separate sets are computed:

* **what the advert offers** — nights, weekends, part-time, full-time, early
  starts, rotating, flexible, weekdays. Explicit negations in the advert
  ("no weekends") remove that pattern.
* **what the client wants / avoids** — from `schedule_constraints`, with
  `No nights`, `No Sundays` and `Weekdays only` translated into hard exclusions
  (weekdays-only implies no nights, no weekends, no Sundays).

| Situation | Score |
|---|---|
| advert offers something the client explicitly avoids | 25 + `schedule conflict: advert offers nights, which the client asked to avoid` |
| overlap between offered pattern and wants | 95 |
| advert silent on pattern | 60 + "confirm before submitting" |
| flexible/shift work advertised | 85 |
| no direct conflict | 72 |

### Certifications — 15 %

```
score = held_required / required_required × 100
```

Softly-worded certificates ("preferred", "an advantage") are **preferred**, not
required, and appear as context (`'forklift' is listed as preferred, not required`)
rather than as a blocker.

### Salary — 10 %

| Situation | Score |
|---|---|
| band contains the expectation | 100 |
| band top > expectation | 100 |
| band top within 12 % below | 85 |
| further below | `max(0, 80 − shortfall × 200)` + gap with the £ shortfall |
| salary not advertised | 60 + "ask the employer for the band" |
| no expectation on file | 65 + "agree a target salary with the client" |

### Language — 10 %

Full marks when every required language is spoken; otherwise
`100 − 25 × missing` (config `matching.language.required_language_penalty`).

---

## 3. Bands and thresholds

| Score | Band | Meaning |
|---|---|---|
| ≥ 85 | `excellent` | submit if the client agrees |
| 70–84 | `strong` | worth a conversation |
| 55–69 | `possible` | gaps are material |
| < 55 | `stretch` | needs a plan (cert, transport, hours) |

| Threshold (config) | Default | Effect |
|---|---|---|
| `min_score_to_store` | 35 | below this a job is not even recorded as a match |
| `min_score_to_alert` | 60 | the specialist's digest only lists these |
| `min_score_auto_shortlist` | 78 | reserved for future automation — still requires approval |
| `certification_gap_band` | 20 | "1 certification away" if closing the gap is worth ≤ 20 points |

---

## 4. "One certification away"

```python
one_away = (len(missing_certs) == 1
            and (100 - cert_dimension_score) * cert_weight <= certification_gap_band
            and total >= min_score_to_store)
```

When true the match carries `certification_away: true`, a
`missing_certifications: ["dbs"]` list, and the first reason reads:

> `1 certification away — with 'dbs' this role moves from 55.7 to about 70.8`

This is the highest-value output for a placement specialist: it converts a
"no" into an actionable plan (book the course, re-apply in 3 weeks).

---

## 5. Worked example

Client: Amara, Leeds, warehouse/customer-service background, counterbalance
forklift + first aid, weekdays only, early starts OK, 45 min commute, £24 000.

| Role | Skills .35 | Location .15 | Schedule .15 | Certs .15 | Salary .10 | Lang .10 | Score | Band |
|---|---|---|---|---|---|---|---|---|
| Customer Service Advisor (Northgate) | 100 | 100 | 95 | 100 | 100 | 100 | **98.0** | excellent |
| Reach Truck Driver (Vale) | 88 | 100 | 72 | 100 | 100 | 100 | **90.0** | excellent |
| Warehouse Operative Nights (Bright) | 88 | 100 | 25 | 100 | 100 | 100 | **80.5** | strong |
| School Administrator (St Anne's) | 33 | 100 | 72 | 0 | 85 | 100 | **55.7** | possible + **1 cert away (DBS)** |

`tests/test_flows.py` and `app/demo.py` print this table on every smoke run, so a
scoring regression is visible immediately.

---

## 6. What the agent does *not* do

* It does not lower a score because a client "seems" less employable.
* It does not invent requirements not present in the advert.
* It does not mark a match approved, shortlisted, or shared.
* It does not email an employer without `Match.status == approved` **and**
  `Client.consent_share_cv == True`.
* It does not silently reinterpret a missing answer — missing data becomes a gap.

## 7. Tuning it

```yaml
matching:
  weights: {skills: 0.40, location: 0.15, schedule: 0.15,
            certifications: 0.10, salary: 0.10, language: 0.10}
  thresholds: {min_score_to_store: 40, min_score_to_alert: 65}
```

Weights must sum to 1.0 — `app/core/config.py::validate` refuses to load
otherwise. After changing weights, run
`python -m app.cli match --client <ref>` and compare the digest before letting the
daily run use them.

---

## 8. Vacancy identity (why a daily rerun cannot duplicate a match)

A match is keyed on `(client_id, job_id)`, so the whole idempotency story rests on
`job_id` being **stable for the same vacancy across runs**.

```
job_id            = "job_" + job_fingerprint[:10]
job_fingerprint   = sha256(employer | title_identity(title) | city)[:16]
job_identity      = employer | title_identity(title) | city        (stored, searchable)
```

`title_identity()` is what makes this survive a marketplace editing a live
posting. It drops brackets, dashes/commas, `ref`/seniority noise and marketing
phrases (`Immediate Start`, `Urgently`, `Full Time`, …), then **sorts the
remaining tokens**:

| Day 1 | Day 2 (provider edit) | Same identity? |
|---|---|---|
| Warehouse Operative (Nights) | Nights Warehouse Operative | ✅ yes |
| Warehouse Operative | Warehouse Operative – Immediate Start | ✅ yes |
| Care Assistant | Senior Care Assistant | ✅ yes |
| Cleaner | Cleaner (Nights) | ✅ merges — the suffix is decoration |
| Cleaner | Night Cleaner | ❌ no — a different shift pattern |
| Reach Truck Driver | Forklift Driver | ❌ no — a different job family |

These are not cosmetic rules; each consequence was a real defect:

- With the old order-sensitive key, renaming a vacancy produced a **second match
  for the same client and job** on the next sweep (reproduced: 1 → 2).
- `upsert_job` therefore also looks the vacancy up on `job_identity`, so a
  re-worded posting **updates** the existing job row (keeping the first `job_id`)
  instead of inserting a new one. Regression tests:
  `test_smoke_regressions.py::TestJobUpsertIsStableAcrossDays`.
- `titles_merge()` is the conservative fallback used only when collapsing
  historical duplicate rows: an exact token match, a multi-word core differing by
  shift words only, or ≥0.90 string similarity with a shared token. It refuses
  `Cleaner` vs `Night Cleaner` on purpose — over-merging would hide a genuine
  second vacancy.

Shift words are **kept** in the identity because "Night Cleaner" is a different
job to someone who cannot work nights; only decorations are ignored.

### Consent is part of eligibility

Flow C matches only clients with `consent_share_cv == True` when
`privacy.require_consent_before_sharing` is set. Matching is the preparation for
sharing a CV, and scoring a non-consenting client achieved two bad things at once:
rows the specialist could never act on, and a match table that grew between sweeps
(the reported `8 → 14`). Skipped clients are audited
(`matching.skipped_no_consent`) and get one `consent_missing` task. Their existing
matches are left alone — a withdrawn consent does not erase history.
