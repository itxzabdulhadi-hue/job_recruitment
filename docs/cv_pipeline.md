# CV generation: template + PDF rendering

## Pipeline

```
Client record (CRM)
      │  CV-relevant subset only — barriers/accommodations excluded by design
      ▼
Jinja2 template  app/cv/templates/cv.html.j2
      │  print CSS, A4, single column, ATS-friendly (no tables for content,
      │  no images, real text — never a scanned image)
      ▼
HTML (kept on disk next to the PDF for auditability)
      │
      ├─ xhtml2pdf  (default; pure python, no system libraries)
      └─ ReportLab platypus  (automatic fallback if xhtml2pdf chokes)
      ▼
PDF  runtime/cv/<client_code>/<fingerprint>-<name>-cv.pdf
      │
      ├─ sha256 recorded
      ├─ attached to the CRM client record (cv_document_id, cv_version += 1)
      ├─ emailed to the client
      └─ logged as `cv_generated` in the audit trail
```

## Why this approach

| Decision | Reason |
|---|---|
| **HTML + CSS** as the authoring format | the specialist can proof it in a browser; no WYSIWYG lock-in; version-diffable |
| **xhtml2pdf** as default renderer | pure Python — installs on a free-tier host with zero system packages; deterministic output |
| **ReportLab fallback** | xhtml2pdf is CSS-2-only and occasionally rejects a character; rather than fail a placement, re-flow the same content |
| **HTML kept beside the PDF** | the audit trail can show exactly what the candidate saw at version N |
| **Fingerprint-named files** | regenerating the same CV overwrites the same path, so re-runs cannot litter storage or produce two "current" PDFs |
| **No photo, single column** | ATS parsers (and most employers) read it correctly; also avoids storing a client's photograph |

## Determinism and idempotency

`Client.cv_fingerprint` is a hash of exactly the fields that reach the template:

```python
(full_name, email, phone, location, postcode, sorted(skills),
 sorted(certifications), work_history text, availability,
 schedule_constraints, transport, languages, salary_expectation,
 preferred_job_types)
```

* Same client + same CV-relevant data → same filename → Flow B **skips** (status
  `duplicate`, `cv_version` unchanged, no email).
* A change to a *confidential* field (`barriers`) does **not** change the
  fingerprint, so the CV is not silently redistributed.
* Regeneration is always possible with `--force`
  (`python -m app.cli cv --client JP-AO-0001 --force`).

## Content rules

| Rule | Enforced by |
|---|---|
| Max 28 words per bullet | `renderer._bullet_split(…, max_words)` (config `flows.B_cv.max_bullet_words`) |
| Duties split on sentences + "then" | `_bullet_split` |
| Headline = latest job title + top 3 skills | `_headline` |
| Profile line derived from real data, never invented | `_summary` (no LLM, no fabrication) |
| Years of experience only when computable | `_years_experience` (non-overlapping year spans) |
| `barriers` / `accommodations` absent | template context never receives them |
| Consent status printed on the CV footer | `consent` / `consent_date` |

## Rendering code

```python
from app.cv.renderer import generate_cv

doc = generate_cv(client, out_dir=Path("runtime/cv"),
                  issuer="Northside Placement Desk", backend="auto")
# {'document_id': 'cv_2d437429…', 'filename': 'amara-okafor-cv.pdf',
#  'path': 'runtime/cv/jp-ao-0001/2d437429…-amara-okafor-cv.pdf',
#  'bytes': 4838, 'sha256': '…', 'pages': 1, 'backend': 'xhtml2pdf',
#  'skipped': False, 'fingerprint': '2d437429…', 'template_version': 'cv-2026-01'}
```

`backend` accepts `auto` (default), `xhtml2pdf`, or `reportlab`.

## Customising the layout

Edit `app/cv/templates/cv.html.j2`. Constrain yourself to CSS 2.1 that xhtml2pdf
supports: `@page` size/margins, font families, colour, `border`, `padding`,
`margin`, inline-block, tables. **Not** supported: flexbox, grid, `box-shadow`,
CSS variables, web fonts. Unsupported properties are ignored with a warning in the
log rather than failing the render.

Rebrand in one place — `config/config.yaml`:

```yaml
flows:
  B_cv:
    issuer: "Northside Placement Desk"
    max_bullet_words: 28
```

The header colour lives in the template (`#10243d`); change it there if you want
a different house style.

## Verification in the test suite

```bash
pytest tests/test_flows.py -k cv          # generation, idempotency, regeneration
pytest tests/test_privacy_consent.py      # barriers never reach the CV
```

Manual check:

```bash
python -m app.cli cv --client JP-AO-0001
open runtime/cv/jp-ao-0001/*.pdf          # or read the .html next to it
```
