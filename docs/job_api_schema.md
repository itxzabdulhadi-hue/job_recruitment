# Job API: normalisation schema + dedupe

Sources: **Adzuna** and **Jooble** (both open, free tiers). Indeed and LinkedIn
public APIs are restricted/deprecated and are deliberately **not** implemented —
`grep -ri "indeed\|linkedin" app/` returns nothing but the config comment that
explains the exclusion.

---

## 1. Canonical `Job` schema

Every provider payload is mapped to this single shape before anything else
touches it (`app/connectors/jobs.py` → `normalize_*` → `to_job`).

| Field | Type | Source mapping (Adzuna) | Source mapping (Jooble) | Matching role |
|---|---|---|---|---|
| `job_id` | `job_<fingerprint>` | derived | derived | identity |
| `title` | str | `title` | `title` | display |
| `normalized_title` | str | `title_key(title)` | `title_key(title)` | dedupe + seniority strip |
| `employer_name` | str | `company.display_name` | `company` | dedupe key + employer contact lookup |
| `location_city` | str | `location.area[-1]` | parsed from `location` | commute score |
| `location_region` | str | `location.area[0]` | — | display |
| `postcode` | str | `location.postcode` | parsed | commute fallback |
| `lat` / `lon` | float | `location.latitude/longitude` | — (city centroid) | haversine commute |
| `description` | str | `description` (tags stripped) | `snippet` | requirement extraction |
| `url` | str | `redirect_url` | `link` | specialist + client clicks |
| `source` | str | `"adzuna"` | `"jooble"` | provenance |
| `source_job_id` | str | `id` | `id` | provenance / re-fetch |
| `sources` | list[str] | `["adzuna"]`, merged on dedupe | `["jooble"]` | proves a vacancy is live on N sites |
| `source_ids` | dict | `{adzuna: id}` | `{jooble: id}` | debugging |
| `salary_min` / `salary_max` | int (annual GBP) | `salary_min/max` | parsed from `salary` | salary score |
| `salary_currency` | str | country map | GBP default | display |
| `salary_period` | str | `"year"` | `"year"` after annualising | normalisation |
| `contract_type` | str | `contract_time` | `type` | schedule score |
| `schedule` | str | extracted flags | extracted flags | schedule score |
| `required_skills` | list[str] | extracted | extracted | skills score |
| `required_certifications` | list[str] | extracted (hard only) | extracted (hard only) | certification score |
| `preferred_skills` / `preferred_certifications` | list[str] | extracted soft mentions | extracted soft mentions | gap explanation only |
| `required_languages` | list[str] | detected | detected | language score |
| `posted_at` | str | `created` | `updated` | freshness |
| `dedupe_fingerprint` | str | `hash(employer, title_key, city)` | same | unique key in CRM |

### Salary normalisation

Marketplaces mix hourly, weekly and annual figures, often inside a sentence.

| Input | Parsed | Why |
|---|---|---|
| `£38,000 per annum` | `38000` | annual already |
| `£26,000 - £28,000` | `26000 – 28000` | range preserved |
| `£12.50 per hour` | `24000` | × 1920 h/yr |
| `£11.44 p/h` | `21965` | same |
| `£12.50` (no unit) | `24000` | decimal ⇒ hourly |
| `£480 per week` | `23040` | × 48 weeks |
| `£12,500` | `12500` | comma ⇒ annual |

Note: "an hourly rate" and "a decimal rate" are detected from the *period token*
applying to the whole phrase, so `£9.50 - £11.00 per hour` annualises **both**
ends (18240 – 21120) rather than mixing bases.

### Requirement extraction (the part that keeps scores honest)

Naively matching keywords produces junk gaps ("missing forklift cert" on an advert
that says *no forklift needed*). The extractor classifies each mention:

| Advert text | Classification |
|---|---|
| `Forklift licence essential` | **required** |
| `Enhanced DBS required` | **required** |
| `Forklift licence preferred` / `an advantage` / `desirable` / `not essential` | **preferred** (never a gap) |
| `No forklift needed` / `not required` / `don't need` | **excluded** (not even preferred) |
| `Full training given` | excluded as a skill requirement |

Negation is scoped to the ~24 characters before the mention and soft language to
the ~40 characters after it, so `"Picking and packing. Forklift preferred."` is
read correctly.

---

## 2. Dedupe logic

```mermaid
flowchart TD
    A[raw payloads from every source] --> B[normalise to Job]
    B --> C{same fingerprint?}
    C -- yes --> MERGE[merge: keep richest record,<br/>union sources + source_ids]
    C -- no --> D{same employer name?}
    D -- no --> KEEP[keep as separate job]
    D -- yes --> E{title similarity ≥ 0.86?}
    E -- no --> KEEP
    E -- yes --> F{same city or ≤ 25 km apart?}
    F -- no --> KEEP
    F -- yes --> G{salary bands within 5%?<br/>(or one side missing)}
    G -- no --> KEEP
    G -- yes --> MERGE
```

Thresholds live in config, not code:

```yaml
job_apis:
  normalization:
    dedupe:
      title_fuzzy_threshold: 0.86
      distance_km_max: 25
      salary_tolerance_pct: 0.02
```

* `normalized_title` strips seniority words, bracket suffixes and punctuation, so
  `Warehouse Operative (Nights)` ≡ `Warehouse Operative - Night Shift`.
* Distance uses haversine on provider coordinates, falling back to a city-centroid
  table (`CITY_COORDS`) when a provider omits lat/lon.
* Merging is **lossless**: the surviving record keeps the longest description,
  the union of skills/certs/schedule flags, and every `source_id`, so a vacancy
  found on two marketplaces is one match with two provenance links.
* The merge is persisted by `CRM.upsert_job`, keyed on `dedupe_fingerprint`, so a
  job seen again on tomorrow's run updates rather than duplicates.

### Worked example (from the demo fixture)

| Source | Title | Employer | Salary |
|---|---|---|---|
| adzuna `demo-1001` | Warehouse Operative (Nights) | Bright Logistics | 24000–27000 |
| jooble `demo-2001` | Warehouse Operative - Night Shift | Bright Logistics | £12.50/h → 24000 |

Result: **one** `Job` with `sources: ["adzuna","jooble"]`,
`source_ids: {adzuna: "demo-1001", jooble: "demo-2001"}`, which becomes **one**
match. `tests/test_matching.py::TestDedupe::test_real_fixture_dedupes` asserts it.

---

## 3. Query construction

```python
what   = preferred_job_types[:2] + skills[:4]
where  = client.location
salary_min = round(client.salary_expectation * 0.75)   # search a little wide
max_days_old = 21
full_time / part_time from client.schedule_constraints
```

Search is deliberately *wider* than the client's stated preference: the scorer,
not the marketplace's relevance rank, decides fit. A role that is 1 certification
away must reach the scorer to be flagged.

## 4. Failure behaviour

| Situation | Behaviour |
|---|---|
| One source returns 5xx | retried with backoff; if still failing, that source returns `[]` and the run continues on the others |
| Source returns malformed rows | the row is skipped, `matching.normalize_error` is audited; other rows survive |
| All sources down | run completes with `unique_jobs: 0`; the specialist sees an empty digest rather than a crash |
| Missing API key | source disabled at wiring time with a log line; demo feed used when nothing is configured |

## 5. Adding a source

1. Implement `JobSource.search(query) -> list[raw dicts]`.
2. Write `normalize_<source>()` returning the canonical dict keys.
3. Register it in `normalize_*` dispatch (`MatchingFlow._normalize_one`) and in
   `build_context()`.
4. Add the credentials to `.env.example` and `config.yaml` (`job_apis.<name>`).
5. Extend `tests/test_connectors.py` with the provider's real response shape.

No change is needed in the scorer, the dedupe logic, the CRM or the flows — that
is the point of the normalisation layer.
