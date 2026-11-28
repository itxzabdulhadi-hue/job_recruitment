"""Google Forms: canonical intake spec + response normalisation.

`FORM_SPEC` is the single definition of the intake form. It is used three ways:
  1. `python -m app.connectors.forms --spec` prints the create/update payload for
     the Google Forms API (so the form is reproducible, not hand-clicked);
  2. `normalize_submission()` maps a real `forms.googleapis.com` response
     (questionId -> answer) onto canonical client field names;
  3. the HTML preview in docs/intake_form.html is generated from it, so the
     specialist can review the wording before it goes live.

Fields flagged `cv_relevant=True` form the CV-relevant subset (spec §4).
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from typing import Any, Literal

from app.core.models import parse_bool, parse_csv, parse_int

FieldType = Literal["short", "paragraph", "choice", "checkboxes", "date", "scale"]


@dataclass
class FormField:
    key: str                       # canonical client field
    label: str
    section: str
    type: FieldType = "short"
    required: bool = False
    options: list[str] = field(default_factory=list)
    help_text: str = ""
    cv_relevant: bool = False
    pii: bool = False
    consent: bool = False
    map_to: str = ""               # explicit override for answer mapping

    @property
    def question_id(self) -> str:
        """Deterministic question id -> stable mapping across form edits."""
        return f"q_{self.key}"


FORM_SPEC: list[FormField] = [
    # ---- 1. Contact -------------------------------------------------------
    FormField("full_name", "Full name", "1. About you", "short", True, pii=True, cv_relevant=True),
    FormField("email", "Email address", "1. About you", "short", True, pii=True),
    FormField("phone", "Phone number", "1. About you", "short", True, pii=True),
    FormField("location", "Town / city you live in", "1. About you", "short", True, cv_relevant=True),
    FormField("postcode", "Postcode (first part is fine)", "1. About you", "short", False,
              pii=True, help_text="Used for commute estimates only."),
    FormField("languages", "Languages you speak", "1. About you", "checkboxes", False,
              options=["English", "Urdu", "Punjabi", "Polish", "Romanian", "Arabic", "Spanish",
                       "Portuguese", "Bengali", "Igbo", "Yoruba", "Somali", "Hindi", "Other"],
              help_text="Select all that apply.", cv_relevant=True),

    # ---- 2. Work history --------------------------------------------------
    FormField("work_history", "Work history — one job per line: Job title | Employer | Dates | "
                              "What you did", "2. Your experience", "paragraph", True,
              help_text="Example: Warehouse Operative | Bright Logistics | 2019–2023 | "
                        "Picked and packed orders, ran stock checks, used a counterbalance truck.",
              cv_relevant=True),
    FormField("skills", "Skills (comma separated)", "2. Your experience", "short", True,
              cv_relevant=True,
              help_text="e.g. forklift, stock control, customer service, Excel"),
    FormField("certifications", "Certifications / licences (comma separated)", "2. Your experience",
              "short", False, cv_relevant=True,
              help_text="e.g. Counterbalance forklift, First aid, DBS, CSCS, HGV Class 2"),

    # ---- 3. Availability --------------------------------------------------
    FormField("availability", "When can you start?", "3. Availability", "choice", True,
              options=["Immediately", "Within 2 weeks", "Within 1 month", "Over 1 month"],
              cv_relevant=True),
    FormField("schedule_constraints", "Schedule constraints", "3. Availability", "checkboxes", False,
              options=["Weekdays only", "Weekends only", "Nights", "Early starts (before 8am)",
                       "School hours only", "No Sundays", "Part-time only", "Full-time only"],
              cv_relevant=True),
    FormField("transport", "How would you get to work?", "3. Availability", "checkboxes", False,
              options=["Own car", "Bus", "Train", "Tram", "Bicycle", "Walk", "Need help with transport"],
              cv_relevant=True),
    FormField("max_commute_minutes", "Longest acceptable commute (minutes)", "3. Availability",
              "scale", False, options=["15", "30", "45", "60", "90"]),

    # ---- 4. Preferences ---------------------------------------------------
    FormField("preferred_job_types", "What kind of work are you looking for?", "4. What you want",
              "checkboxes", True,
              options=["Warehouse / logistics", "Retail", "Customer service", "Cleaning",
                       "Hospitality", "Care work", "Administration", "Driving", "Construction",
                       "Manufacturing", "Any"],
              cv_relevant=True),
    FormField("salary_expectation", "Annual salary expectation (numbers only, GBP)", "4. What you want",
              "short", False, cv_relevant=True),

    # ---- 5. Support needs -------------------------------------------------
    FormField("barriers", "Is there anything that makes finding work harder?", "5. Support", "paragraph",
              False, pii=True,
              help_text="Optional. e.g. gaps in employment, caring responsibilities, health. "
                        "Confidential — never shared with employers."),
    FormField("accommodations", "Any adjustments an employer should know about?", "5. Support",
              "paragraph", False, pii=True,
              help_text="Optional. e.g. wheelchair access, flexible hours, quiet workspace."),

    # ---- 6. Consent -------------------------------------------------------
    FormField("consent_share_cv",
              "I agree that Job Placement Assistant may share my CV with employers for roles I "
              "am being put forward for. I can withdraw this at any time by replying to any email.",
              "6. Consent", "choice", True, options=["Yes, I agree", "No, not yet"],
              consent=True, help_text="Required before we can send your CV anywhere."),
]


def spec_by_key() -> dict[str, FormField]:
    return {f.key: f for f in FORM_SPEC}


def cv_subset() -> list[FormField]:
    return [f for f in FORM_SPEC if f.cv_relevant]


def google_form_payload() -> dict[str, Any]:
    """Payload for forms.create / forms.batchUpdate (Google Forms API v1)."""
    items: list[dict[str, Any]] = []
    last_section = None
    for f in FORM_SPEC:
        if f.section != last_section:
            items.append({
                "title": f.section,
                "description": "",
                "pageBreakItem": {},
            })
            last_section = f.section
        item: dict[str, Any] = {
            "title": f.label,
            "description": f.help_text or None,
            "questionItem": {"question": {
                "questionId": f.question_id,
                "required": f.required,
            }},
        }
        q = item["questionItem"]["question"]
        if f.type == "paragraph":
            q["textQuestion"] = {"paragraph": True}
        elif f.type == "short":
            q["textQuestion"] = {"paragraph": False}
        elif f.type == "choice":
            q["choiceQuestion"] = {"type": "RADIO", "options": [{"value": o} for o in f.options]}
        elif f.type == "checkboxes":
            q["choiceQuestion"] = {"type": "CHECKBOX", "options": [{"value": o} for o in f.options]}
        elif f.type == "scale":
            q["scaleQuestion"] = {"low": 15, "high": 90,
                                  "lowLabel": "15 min", "highLabel": "90+ min"}
        if item["description"] is None:
            item.pop("description")
        items.append(item)
    return {"info": {"title": "Job Placement Assistant — Client Intake",
                     "documentTitle": "Job Placement Assistant — Client Intake"},
            "items": items}


class GoogleFormNormalizer:
    """Maps a raw Forms API response onto canonical client fields.

    Accepts three shapes:
      * real API:   {"responseId","answers":{"<questionId>":{"textAnswers":{"answers":[{"value":..}]}}}}
      * form-ish:   {"answers": [{"question": "...", "answer": "..."}]}
      * flat dict:  {"Full name": "...", "Email address": "..."}
    """

    name = "google_forms"

    def __init__(self, spec: list[FormField] | None = None) -> None:
        self.spec = spec or FORM_SPEC
        self.by_qid = {f.question_id: f for f in self.spec}
        self.by_label = {f.label.strip().lower(): f for f in self.spec}
        self.by_key = {f.key: f for f in self.spec}

    # -- extraction ---------------------------------------------------------
    def _raw_pairs(self, payload: dict[str, Any]) -> list[tuple[str, Any]]:
        if "answers" in payload and isinstance(payload["answers"], dict):
            out = []
            for qid, ans in payload["answers"].items():
                values = []
                for ta in (ans.get("textAnswers", {}) or {}).get("answers", []) or []:
                    if "value" in ta:
                        values.append(ta["value"])
                out.append((qid, values if len(values) > 1 else (values[0] if values else "")))
            return out
        if "answers" in payload and isinstance(payload["answers"], list):
            return [(str(a.get("question") or a.get("questionId") or ""),
                     a.get("answer") or a.get("value") or "") for a in payload["answers"]]
        skip = {"responseId", "submittedAt", "createTime", "lastSubmittedTime",
                "formId", "respondentEmail", "profile", "_meta", "answers"}
        return [(k, v) for k, v in payload.items() if k not in skip]

    def _field_for(self, question: str) -> FormField | None:
        q = str(question).strip()
        return self.by_qid.get(q) or self.by_label.get(q.lower()) or self.by_key.get(q)

    # -- public -------------------------------------------------------------
    def normalize_submission(self, payload: dict[str, Any]) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        unmapped: dict[str, Any] = {}
        flags: list[str] = []
        for question, value in self._raw_pairs(payload):
            fld = self._field_for(question)
            if fld is None:
                unmapped[str(question)] = value
                flags.append(f"unmapped_question:{question}")
                continue
            answers[fld.key] = self._coerce(fld, value)
        if unmapped:
            answers["_unmapped"] = unmapped
        answers["_flags"] = flags
        answers["_response_id"] = str(payload.get("responseId") or payload.get("id") or "")
        answers["_submitted_at"] = str(
            payload.get("lastSubmittedTime") or payload.get("submittedAt")
            or payload.get("createTime") or ""
        )
        return answers

    @staticmethod
    def _coerce(fld: FormField, value: Any) -> Any:
        # unwrap {"textAnswers": {"answers": [{"value": ...}]}} shapes
        if isinstance(value, dict) and "textAnswers" in value:
            texts = [a.get("value", "") for a in
                     (value.get("textAnswers") or {}).get("answers", []) or []]
            value = texts if len(texts) > 1 else (texts[0] if texts else "")
        elif isinstance(value, dict) and "value" in value:
            value = value["value"]
        if isinstance(value, list) and fld.type not in {"checkboxes"}:
            value = value[0] if value else ""
        if fld.type == "checkboxes":
            items = value if isinstance(value, list) else [value]
            return ", ".join(str(v).strip() for v in items if str(v).strip())
        if fld.key == "consent_share_cv":
            return value if isinstance(value, bool) else parse_bool(value)
        if fld.key == "max_commute_minutes":
            return parse_int(value)
        if fld.key == "salary_expectation":
            return parse_int(value)
        return "" if value is None else str(value).strip()


def _is_empty(value: Any) -> bool:
    """Empty means "no answer". False/0 are real answers (e.g. consent declined)."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


def validate_intake(answers: dict[str, Any], *, spec: list[FormField] | None = None
                    ) -> tuple[bool, list[str], list[str]]:
    """Return (ok, errors, warnings). Shape validation only — no judgement calls."""
    spec = spec or FORM_SPEC
    errors: list[str] = []
    warnings: list[str] = list(answers.get("_flags", []))
    from app.core.models import EMAIL_RE, normalize_phone

    for fld in spec:
        value = answers.get(fld.key)
        empty = _is_empty(value)
        if fld.consent:
            # required = the question must have been answered at all; "No" is valid
            if fld.required and fld.key not in answers:
                errors.append(f"consent question not answered: {fld.label}")
            continue
        if fld.required and empty:
            errors.append(f"missing required field: {fld.label} ({fld.key})")
            continue
        if empty:
            continue
        if fld.key == "email" and not EMAIL_RE.match(str(value)):
            errors.append(f"invalid email address: {value!r}")
        if fld.key == "phone" and len(normalize_phone(str(value))) < 9:
            errors.append(f"invalid phone number: {value!r}")
        if fld.key == "skills" and len(parse_csv(value)) == 0:
            warnings.append("no usable skills parsed — matching quality will be low")
        if fld.key == "salary_expectation":
            n = parse_int(value)
            if n is not None and n < 1000:
                warnings.append("salary expectation looks low (annual?) — confirm with client")
        if fld.type == "choice" and fld.options and str(value) not in fld.options:
            warnings.append(f"unexpected option for {fld.key}: {value!r}")
        if fld.type == "checkboxes" and fld.options:
            for item in parse_csv(value):
                if not any(item == o.lower() for o in fld.options):
                    warnings.append(f"unexpected option for {fld.key}: {item!r}")
    return (not errors), errors, warnings


def render_html() -> str:
    """Printable preview of the intake form (docs/intake_form.html)."""
    import html as _html

    sections: dict[str, list[FormField]] = {}
    for f in FORM_SPEC:
        sections.setdefault(f.section, []).append(f)

    def control(f: FormField) -> str:
        if f.type == "paragraph":
            return '<textarea rows="4" placeholder="' + _html.escape(f.help_text) + '"></textarea>'
        if f.type == "short":
            ph = f' placeholder="{_html.escape(f.help_text)}"' if f.help_text else ""
            return f'<input type="text"{ph}>'
        if f.type in {"choice", "checkboxes"}:
            kind = "radio" if f.type == "choice" else "checkbox"
            opts = "".join(
                f'<label class="opt"><input type="{kind}" name="{f.key}"> {_html.escape(o)}</label>'
                for o in f.options)
            return f'<div class="opts">{opts}</div>'
        if f.type == "scale":
            return ('<input type="range" min="15" max="90" step="15" value="45">'
                    '<div class="scale"><span>15 min</span><span>90+ min</span></div>')
        return '<input type="text">'

    body = []
    for section, fields in sections.items():
        body.append(f'<h2>{_html.escape(section)}</h2>')
        for f in fields:
            req = ' <span class="req">*</span>' if f.required else ""
            help_html = (f'<div class="help">{_html.escape(f.help_text)}</div>'
                         if f.help_text else "")
            tag = "" if not f.cv_relevant else '<span class="tag">used for your CV</span>'
            body.append(
                f'<div class="q"><label class="label">{_html.escape(f.label)}{req}{tag}</label>'
                f'{help_html}{control(f)}</div>')
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Client intake — Job Placement Assistant</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{{font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  max-width:720px;margin:0 auto;padding:28px 20px 80px;color:#15202b;background:#f6f8fa}}
h1{{font-size:22px;margin:0 0 4px}} .intro{{color:#5b6b7b;margin:0 0 24px;font-size:14px}}
h2{{font-size:13px;text-transform:uppercase;letter-spacing:.7px;color:#2b4a63;
  border-bottom:1px solid #dde4ea;padding-bottom:6px;margin:26px 0 10px}}
.q{{background:#fff;border:1px solid #e2e8ee;border-radius:9px;padding:14px 16px;margin:0 0 10px}}
.label{{display:block;font-weight:600;margin-bottom:4px}}
.req{{color:#b3261e}} .help{{color:#6b7c8c;font-size:13px;margin-bottom:8px}}
.tag{{font-size:11px;background:#e7f3ed;color:#1f6f52;padding:1px 7px;border-radius:9px;
  margin-left:6px;font-weight:500}}
input[type=text],textarea{{width:100%;padding:8px 10px;border:1px solid #cfd8e0;border-radius:6px;
  font:inherit;background:#fff}}
textarea{{resize:vertical}}
.opts{{display:flex;flex-wrap:wrap;gap:8px 16px}}
.opt{{display:flex;align-items:center;gap:6px;font-size:14px;color:#2b3a48}}
.scale{{display:flex;justify-content:space-between;font-size:12px;color:#6b7c8c;margin-top:2px}}
input[type=range]{{width:100%}}
button{{margin-top:22px;background:#1f6f52;color:#fff;border:0;padding:11px 22px;
  border-radius:8px;font:inherit;font-weight:600}}
.note{{font-size:12px;color:#6b7c8c;margin-top:18px}}
</style></head><body>
<h1>Client intake</h1>
<p class="intro">This is a static preview of the Google Form the agent creates.
Fields tagged <span class="tag">used for your CV</span> feed the CV generator.
Nothing here runs; it exists so the specialist can proof the wording before launch.</p>
{''.join(body)}
<button>Submit</button>
<p class="note">Preview generated from <code>app/connectors/forms.py</code> — do not edit by hand.</p>
</body></html>"""


def main(argv: list[str]) -> int:
    if "--html" in argv:
        print(render_html())
        return 0
    if "--spec" in argv:
        print(json.dumps({"form": google_form_payload(),
                          "field_count": len(FORM_SPEC),
                          "cv_relevant_fields": [f.key for f in cv_subset()]}, indent=2))
        return 0
    if "--json" in argv:
        print(json.dumps({
            "fields": [{
                "key": f.key, "label": f.label, "section": f.section, "type": f.type,
                "required": f.required, "options": f.options, "help_text": f.help_text,
                "cv_relevant": f.cv_relevant, "pii": f.pii, "consent": f.consent,
                "question_id": f.question_id,
            } for f in FORM_SPEC]}, indent=2))
        return 0
    print(__doc__)
    print(f"{len(FORM_SPEC)} fields, {len(cv_subset())} CV-relevant")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
