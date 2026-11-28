"""Canonical entity model + normalization helpers.

These dataclasses are the contract shared by every flow and every connector.
The CRM stores exactly these fields (see docs/crm_data_model.md); Sheets is a
projection of the same shapes. Normalization here is what makes the system
idempotent: two identical form submissions must produce byte-identical
dedupe keys so the second one is a no-op.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Iterable

# --------------------------------------------------------------------------- #
# Normalization primitives
# --------------------------------------------------------------------------- #
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def slug(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def normalize_email(value: str | None) -> str:
    return (value or "").strip().lower()


def normalize_phone(value: str | None) -> str:
    """Keep digits only, with a UK-ish default: 07700 900123 -> 447700900123."""
    digits = re.sub(r"\D", "", value or "")
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0"):
        digits = "44" + digits[1:]
    return digits


def normalize_text(value: str | None) -> str:
    v = unicodedata.normalize("NFKD", value or "").strip().lower()
    v = re.sub(r"[\u2010-\u2015]", "-", v)
    return re.sub(r"\s+", " ", v)


def title_key(value: str | None) -> str:
    """Strip seniority noise + punctuation so 'Warehouse Operative (Nights)' ~= 'warehouse operative'."""
    v = normalize_text(value)
    v = re.sub(r"[\(\[](?:(?![\)\]]).)*[\)\]]", " ", v)   # (Nights) / [Nights]
    v = re.sub(r"[-–|/,].*$", " ", v)
    v = re.sub(r"\b(m\/f\/d|h\/f|ref|ref:|job id)\b", " ", v)
    v = re.sub(r"\b(senior|sr|junior|jr|lead|trainee|apprentice)\b", " ", v)
    return re.sub(r"\s+", " ", v).strip()


def parse_date(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%b-%Y", "%Y/%m/%d", "%d %B %Y"):
        try:
            return datetime.strptime(text[: len(fmt) + 6].strip(), fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


POSITIVE_CONSENT = {"yes", "y", "true", "1", "on", "consent", "i agree", "agreed",
                    "yes, i agree", "agree", "yes i agree"}
NEGATIVE_CONSENT = {"no", "n", "false", "0", "off", "decline", "no, not yet",
                    "not yet", "disagree", "i do not agree"}


def parse_bool(value: Any) -> bool:
    """Consent parsing that tolerates form wording ("Yes, I agree").

    Explicit negatives win over the word "agree" so "I do not agree" is False.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = normalize_text(str(value))
    if not text:
        return False
    if text in NEGATIVE_CONSENT:
        return False
    if text in POSITIVE_CONSENT:
        return True
    has_negative = any(marker in text for marker in
                       ("not agree", "do not", "don't", "no ", "decline", "withdraw"))
    if has_negative:
        return False
    return any(tok in text for tok in ("agree", "consent", "yes"))


def _titlecase(value: str) -> str:
    """keep 'and'/'of' lower, capitalise place/language names for CV display."""
    small = {"and", "of", "the", "de", "van", "bin"}
    words = str(value).split()
    return " ".join(w if w.lower() in small and i else w[:1].upper() + w[1:].lower()
                    for i, w in enumerate(words))


def parse_csv(value: Any) -> list[str]:
    """'forklift, excel; customer service' -> ['forklift','excel','customer service']."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items: Iterable[Any] = value
    else:
        items = re.split(r"[,;\n|·]+", str(value))
    out: list[str] = []
    for raw in items:
        item = normalize_text(str(raw))
        if item and item not in out:
            out.append(item)
    return out


def parse_int(value: Any, default: int | None = None) -> int | None:
    if value is None or value == "":
        return default
    m = re.search(r"-?\d+", str(value).replace(",", ""))
    return int(m.group()) if m else default


def stable_hash(*parts: Any, length: int = 12) -> str:
    body = "|".join(normalize_text(str(p)) for p in parts)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:length]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# Client (master record — the spine of the system)
# --------------------------------------------------------------------------- #
@dataclass
class WorkHistoryEntry:
    employer: str = ""
    job_title: str = ""
    start: str = ""
    end: str = ""
    duties: str = ""

    @classmethod
    def from_form_line(cls, line: str) -> "WorkHistoryEntry":
        """Parse the intake form convention:

            Job title | Employer | 2019-2023 | What you did

        Every field is optional and pipes may be omitted entirely; whatever is
        left becomes the duties text so no information is ever lost.
        """
        raw = (line or "").strip().lstrip("-•* ").strip()
        if not raw:
            return cls()
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) == 1:
            # try "Job title at Employer (2019-2023)"
            m = re.match(r"^(?P<title>[^()]{3,60}?)\s+(?:at|@)\s+(?P<emp>[^()]{2,60})"
                         r"(?:\s*\((?P<dates>[^)]*)\))?\s*[.:—-]?\s*(?P<rest>.*)$",
                         raw, re.I)
            if m:
                start, end = cls._split_dates(m.group("dates") or "")
                return cls(job_title=m.group("title").strip(), employer=m.group("emp").strip(),
                           start=start, end=end, duties=m.group("rest").strip())
            return cls(duties=raw)
        entry = cls()
        if parts[0] and not re.search(r"\d{4}", parts[0]):
            entry.job_title = parts[0]
            parts = parts[1:]
        if parts and not re.search(r"\d{4}", parts[0]):
            entry.employer = parts[0]
            parts = parts[1:]
        if parts and re.search(r"\d{4}|present|current", parts[0], re.I):
            entry.start, entry.end = cls._split_dates(parts[0])
            parts = parts[1:]
        entry.duties = " ".join(p for p in parts if p).strip()
        return entry

    @staticmethod
    def _split_dates(value: str) -> tuple[str, str]:
        text = (value or "").strip()
        if not text:
            return "", ""
        m = re.match(r"^(?P<a>\d{4}|[A-Za-z]{3,9} \d{4})\s*(?:[-–—]|to)\s*"
                     r"(?P<b>\d{4}|[A-Za-z]{3,9} \d{4}|present|current|now)$", text, re.I)
        if m:
            return m.group("a"), ("present" if m.group("b").lower() in
                                  {"present", "current", "now"} else m.group("b"))
        if re.fullmatch(r"\d{4}|present|current", text, re.I):
            return "", text
        return text, ""

    @classmethod
    def from_any(cls, value: Any) -> "WorkHistoryEntry":
        if isinstance(value, WorkHistoryEntry):
            return value
        if isinstance(value, dict):
            return cls(
                employer=str(value.get("employer", value.get("company", ""))),
                job_title=str(value.get("job_title", value.get("title", ""))),
                start=str(value.get("start", value.get("from", ""))),
                end=str(value.get("end", value.get("to", ""))),
                duties=str(value.get("duties", value.get("description", ""))),
            )
        return cls(duties=str(value))


@dataclass
class Client:
    # identity
    client_id: str
    client_code: str
    full_name: str
    email: str = ""
    phone: str = ""
    location: str = ""
    postcode: str = ""
    # profile
    work_history: list[WorkHistoryEntry] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    certifications: list[str] = field(default_factory=list)
    availability: str = ""
    schedule_constraints: str = ""
    transport: list[str] = field(default_factory=list)
    max_commute_minutes: int | None = None
    languages: list[str] = field(default_factory=list)
    barriers: str = ""
    accommodations: str = ""
    preferred_job_types: list[str] = field(default_factory=list)
    salary_expectation: int | None = None
    salary_currency: str = "GBP"
    # consent + lifecycle
    consent_share_cv: bool = False
    consent_text_version: str = ""
    consent_at: str = ""
    pipeline_stage: str = "new_intake"
    cv_document_id: str = ""
    cv_generated_at: str = ""
    cv_version: int = 0
    source: str = "google_form"
    dedupe_key: str = ""
    created_at: str = ""
    updated_at: str = ""

    @property
    def first_name(self) -> str:
        return (self.full_name or "").strip().split(" ")[0] if self.full_name else "there"

    @property
    def email_normalized(self) -> str:
        return normalize_email(self.email)

    @property
    def phone_normalized(self) -> str:
        return normalize_phone(self.phone)

    @property
    def cv_fingerprint(self) -> str:
        """Changes iff CV-relevant data changes -> drives Flow B update trigger."""
        parts = [
            self.full_name, self.email, self.phone, self.location, self.postcode,
            " ".join(sorted(self.skills)), " ".join(sorted(self.certifications)),
            " ".join(f"{w.employer}{w.job_title}{w.duties}" for w in self.work_history),
            self.availability, self.schedule_constraints,
            " ".join(sorted(self.transport)), " ".join(sorted(self.languages)),
            str(self.salary_expectation), " ".join(sorted(self.preferred_job_types)),
        ]
        return stable_hash(*parts, length=16)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["work_history"] = [asdict(w) for w in self.work_history]
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Client":
        data = dict(data)
        wh = data.get("work_history") or []
        if isinstance(wh, str):
            wh = [{"duties": wh}]
        data["work_history"] = [WorkHistoryEntry.from_any(w) for w in wh]
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})

    @classmethod
    def from_form(cls, answers: dict[str, Any], *, client_id: str, client_code: str) -> "Client":
        """Map canonicalised intake answers -> Client. Validation happens in flows.A."""
        wh_raw = answers.get("work_history")
        if isinstance(wh_raw, str):
            entries = [WorkHistoryEntry.from_form_line(line)
                       for line in wh_raw.splitlines() if line.strip()]
        elif isinstance(wh_raw, list):
            entries = [WorkHistoryEntry.from_any(w) for w in wh_raw]
        else:
            entries = []
        consent = parse_bool(answers.get("consent_share_cv"))
        return cls(
            client_id=client_id,
            client_code=client_code,
            full_name=str(answers.get("full_name", "")).strip(),
            email=normalize_email(answers.get("email")),
            phone=str(answers.get("phone", "")).strip(),
            location=str(answers.get("location", "")).strip(),
            postcode=str(answers.get("postcode", "")).strip().upper(),
            work_history=entries,
            skills=parse_csv(answers.get("skills")),
            certifications=parse_csv(answers.get("certifications")),
            availability=str(answers.get("availability", "")).strip(),
            schedule_constraints=str(answers.get("schedule_constraints", "")).strip(),
            transport=parse_csv(answers.get("transport")),
            max_commute_minutes=parse_int(answers.get("max_commute_minutes")),
            languages=[_titlecase(x) for x in
                       (parse_csv(answers.get("languages")) or ["english"])],
            barriers=str(answers.get("barriers", "")).strip(),
            accommodations=str(answers.get("accommodations", "")).strip(),
            preferred_job_types=parse_csv(answers.get("preferred_job_types")),
            salary_expectation=parse_int(answers.get("salary_expectation")),
            consent_share_cv=consent,
            consent_text_version=str(answers.get("consent_text_version", "2026-01-v1")),
            consent_at=now_iso() if consent else "",
            created_at=now_iso(),
            updated_at=now_iso(),
        )


def build_dedupe_key(email: str | None, phone: str | None, full_name: str = "") -> str:
    """Stable identity for 'is this the same human?' — email, else phone, else name."""
    e, p = normalize_email(email), normalize_phone(phone)
    if e:
        return f"email:{e}"
    if p:
        return f"phone:{p}"
    return f"name:{normalize_text(full_name)}"


def build_client_code(full_name: str, *, seq: int) -> str:
    initials = "".join(w[0] for w in normalize_text(full_name).split()[:2]).upper() or "CL"
    return f"JP-{initials}-{seq:04d}"


# --------------------------------------------------------------------------- #
# Employer
# --------------------------------------------------------------------------- #
@dataclass
class Employer:
    employer_id: str
    name: str
    contact_name: str = ""
    contact_email: str = ""
    phone: str = ""
    location: str = ""
    sector: str = ""
    dedupe_key: str = ""
    created_at: str = ""

    @classmethod
    def from_job(cls, employer_id: str, job: dict[str, Any]) -> "Employer":
        name = str(job.get("employer_name") or "Unknown employer").strip()
        return cls(
            employer_id=employer_id,
            name=name,
            contact_email=normalize_email(job.get("employer_contact_email")),
            location=str(job.get("location_city") or ""),
            dedupe_key=f"emp:{slug(name)}",
            created_at=now_iso(),
        )


# --------------------------------------------------------------------------- #
# Job (normalized across Adzuna / Jooble / demo feed)
# --------------------------------------------------------------------------- #
@dataclass
class Job:
    job_id: str
    title: str
    normalized_title: str
    employer_name: str
    location_city: str
    location_region: str = ""
    postcode: str = ""
    lat: float | None = None
    lon: float | None = None
    description: str = ""
    url: str = ""
    source: str = ""
    source_job_id: str = ""
    sources: list[str] = field(default_factory=list)
    source_ids: dict[str, str] = field(default_factory=dict)
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str = "GBP"
    salary_period: str = "year"
    contract_type: str = ""
    schedule: str = ""
    hours_per_week: int | None = None
    required_skills: list[str] = field(default_factory=list)
    required_certifications: list[str] = field(default_factory=list)
    preferred_skills: list[str] = field(default_factory=list)
    preferred_certifications: list[str] = field(default_factory=list)
    required_languages: list[str] = field(default_factory=list)
    posted_at: str = ""
    dedupe_fingerprint: str = ""
    # Cross-run identity: employer|order-insensitive-title|city. The fingerprint
    # above is a hash of the same parts, so a provider re-wording the title changes
    # both — this key is what `upsert_job` searches on to recognise the vacancy it
    # already stores instead of inserting a second row (and a second match).
    job_identity: str = ""
    seen_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def salary_mid(self) -> int | None:
        if self.salary_min and self.salary_max:
            return (self.salary_min + self.salary_max) // 2
        return self.salary_min or self.salary_max


# --------------------------------------------------------------------------- #
# Match (score + reasons + gaps — the recommendation, never a decision)
# --------------------------------------------------------------------------- #
@dataclass
class DimensionScore:
    name: str
    weight: float
    score: float          # 0..100
    weighted: float
    reasons: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)


@dataclass
class Match:
    match_id: str
    client_id: str
    client_code: str
    job_id: str
    job_title: str
    employer_name: str
    score: float
    band: str
    dimensions: list[DimensionScore] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    missing_certifications: list[str] = field(default_factory=list)
    certification_away: bool = False
    status: str = "recommended"     # recommended | approved | declined | shared
    run_id: str = ""
    scored_at: str = ""
    client_name: str = ""
    job_url: str = ""
    location: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["dimensions"] = [asdict(x) for x in self.dimensions]
        return d


# --------------------------------------------------------------------------- #
# Outreach / Interview / FollowUp
# --------------------------------------------------------------------------- #
@dataclass
class Outreach:
    outreach_id: str
    client_id: str
    match_id: str
    job_id: str
    channel: str = "gmail"
    recipient_kind: str = "employer"   # employer | client
    recipient: str = ""
    subject: str = ""
    body: str = ""
    status: str = "drafted"            # drafted | sent | failed | approved
    provider_message_id: str = ""
    attachment_id: str = ""
    approval_required: bool = True
    approved_by: str = ""
    sent_at: str = ""
    dedupe_key: str = ""
    created_at: str = ""


@dataclass
class Interview:
    interview_id: str
    client_id: str
    match_id: str
    job_id: str
    employer_name: str
    job_title: str
    status: str = "scheduled"
    starts_at: str = ""
    ends_at: str = ""
    timezone: str = "Europe/London"
    meet_link: str = ""
    calendar_event_id: str = ""
    attendees: list[str] = field(default_factory=list)
    dedupe_key: str = ""
    created_at: str = ""


@dataclass
class FollowUp:
    followup_id: str
    client_id: str
    kind: str                        # post_interview | placement_checkin
    due_at: str = ""
    days_marker: int = 0
    job_id: str = ""
    status: str = "pending"          # pending | sent | answered | closed
    outcome: str = ""                # yes | no | waiting | placed | withdrawn
    responses: dict[str, Any] = field(default_factory=dict)
    dedupe_key: str = ""
    created_at: str = ""
