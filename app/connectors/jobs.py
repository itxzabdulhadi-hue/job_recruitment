"""Job marketplace sources + normalization + cross-source dedupe.

Sources
  * Adzuna  — open API, `api.adzuna.com/v1/api/jobs/{country}/search/{page}`
  * Jooble  — open API, POST `jooble.org/api/{key}` with keywords/location
  * DemoFeed — deterministic fixtures shaped like the two above (offline mode)

Indeed and LinkedIn are intentionally absent: their public APIs are
restricted/deprecated (spec §9). Nothing here references them.

Normalization produces `models.Job`. Dedupe collapses the same vacancy across
sources using a fingerprint on (employer, normalized title, city) plus a fuzzy
title check and a distance/salary sanity gate, then merges provenance into
`job.sources` / `job.source_ids` so nothing is lost.
"""
from __future__ import annotations

import difflib
import json
import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from app.connectors.base import JobSource
from app.connectors.http import HttpTransport
from app.core.config import REPO_ROOT
from app.core.errors import PermanentError, RetryableError
from app.core.models import (
    Job, normalize_text, now_iso, parse_date, stable_hash, title_key,
)

log = logging.getLogger("jpa.jobs")

CURRENCY_BY_COUNTRY = {"gb": "GBP", "us": "USD", "ie": "EUR", "de": "EUR",
                       "nl": "EUR", "fr": "EUR", "pk": "PKR", "au": "AUD", "ca": "CAD"}

# City centroids used for commute/distance scoring when a provider gives no coords.
CITY_COORDS: dict[str, tuple[float, float]] = {
    "leeds": (53.8008, -1.5491), "manchester": (53.4808, -2.2426),
    "birmingham": (52.4862, -1.8904), "bradford": (53.7960, -1.7594),
    "sheffield": (53.3811, -1.4701), "wakefield": (53.6833, -1.4977),
    "huddersfield": (53.6458, -1.7850), "york": (53.9599, -1.0873),
    "london": (51.5072, -0.1276), "liverpool": (53.4084, -2.9916),
    "nottingham": (52.9548, -1.1581), "bristol": (51.4545, -2.5879),
    "newcastle": (54.9783, -1.6178), "glasgow": (55.8642, -4.2518),
    "lahore": (31.5204, 74.3587), "karachi": (24.8607, 67.0011),
    "islamabad": (33.6844, 73.0479),
}

SENIORITY_HINTS = {
    "senior", "sr", "junior", "jr", "lead", "principal", "trainee", "apprentice",
    "assistant", "manager", "supervisor", "head of",
}


# --------------------------------------------------------------------------- #
# Raw source connectors
# --------------------------------------------------------------------------- #
class AdzunaSource(JobSource):  # type: ignore[misc]
    name = "adzuna"

    def __init__(self, *, app_id: str, app_key: str, base_url: str, country: str = "gb",
                 results_per_page: int = 50, max_pages: int = 2,
                 transport: HttpTransport | None = None) -> None:
        if not app_id or not app_key:
            raise PermanentError("Adzuna requires ADZUNA_APP_ID and ADZUNA_APP_KEY")
        self.app_id, self.app_key = app_id, app_key
        self.base_url = base_url.rstrip("/")
        self.country = country
        self.results_per_page = results_per_page
        self.max_pages = max_pages
        self.http = transport or HttpTransport()

    def search(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        what = query.get("what") or ""
        where = query.get("where") or ""
        for page in range(1, self.max_pages + 1):
            url = f"{self.base_url}/{self.country}/search/{page}"
            params = {
                "app_id": self.app_id, "app_key": self.app_key,
                "results_per_page": min(self.results_per_page, 50),
                "what": what, "where": where,
                "content-type": "application/json",
            }
            if query.get("max_days_old"):
                params["max_days_old"] = query["max_days_old"]
            if query.get("salary_min"):
                params["salary_min"] = query["salary_min"]
            if query.get("full_time") or query.get("part_time"):
                params["full_time"] = "1" if query.get("full_time") else "0"
                params["part_time"] = "1" if query.get("part_time") else "0"
            payload = self.http.get(url, params=params)
            batch = payload.get("results") or []
            results.extend(batch)
            if len(batch) < params["results_per_page"]:
                break
        return results


class JoobleSource(JobSource):  # type: ignore[misc]
    name = "jooble"

    def __init__(self, *, api_key: str, base_url: str = "https://jooble.org/api",
                 transport: HttpTransport | None = None) -> None:
        if not api_key:
            raise PermanentError("Jooble requires JOOBLE_API_KEY")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.http = transport or HttpTransport()

    def search(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "keywords": query.get("what") or "",
            "location": query.get("where") or "",
            "page": "1",
        }
        if query.get("salary_min"):
            body["salary"] = str(query["salary_min"])
        if query.get("max_days_old"):
            body["searchMode"] = "1"
        payload = self.http.post(f"{self.base_url}/{self.api_key}", json_body=body)
        return payload.get("jobs") or []


class DemoJobSource(JobSource):  # type: ignore[misc]
    """Deterministic synthetic vacancies shaped like Adzuna/Jooble payloads."""

    name = "demo_feed"

    def __init__(self, fixture: str | Path | None = None) -> None:
        if fixture is None:
            fixture = REPO_ROOT / "tests" / "fixtures" / "jobs_demo.json"
        p = Path(fixture)
        self.fixture = p if p.is_absolute() else REPO_ROOT / p
        if not self.fixture.exists():
            raise PermanentError(f"demo job fixture not found: {self.fixture}")
        self.data = json.loads(self.fixture.read_text())

    def search(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        """Location-filter + keyword-rank, the way a real marketplace behaves.

        Real APIs return a relevance-ranked window rather than a hard filter, so
        the demo does the same: every vacancy in the client's area is a
        candidate, ordered by how many query tokens it contains, with a small
        random-free tiebreak on recency. This keeps low-relevance roles in the
        pool so the *scorer* — not the search — decides what is a fit.
        """
        where_tokens = [t for t in re.split(r"[\s,]+", normalize_text(query.get("where") or ""))
                        if len(t) > 3]
        tokens = [t for t in re.split(r"[\s,]+", normalize_text(query.get("what") or ""))
                  if len(t) > 2]
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for job in self.data["jobs"]:
            raw_loc = job.get("location", "")
            if isinstance(raw_loc, dict):
                jloc = normalize_text(raw_loc.get("display_name", "") or " ".join(
                    str(a) for a in raw_loc.get("area") or []))
            else:
                jloc = normalize_text(str(raw_loc))
            if where_tokens and not any(tok in jloc for tok in where_tokens):
                continue
            text = normalize_text(" ".join(str(job.get(k, "") or "") for k in (
                "title", "description", "snippet")))
            relevance = sum(1 for t in set(tokens) if t in text)
            scored.append((relevance, str(job.get("created") or job.get("updated") or ""), job))
        scored.sort(key=lambda row: (-row[0], row[1]), reverse=False)
        # keep highly relevant first, then the rest (marketplaces always pad results)
        ranked = [job for relevance, _, job in scored if relevance > 0]
        padding = [job for relevance, _, job in scored if relevance == 0]
        limit = int(query.get("results_per_page") or 50)
        return (ranked + padding)[:limit]


# --------------------------------------------------------------------------- #
# Normalization
# --------------------------------------------------------------------------- #
def _salary_from_adzuna(raw: dict[str, Any]) -> tuple[int | None, int | None]:
    lo, hi = raw.get("salary_min"), raw.get("salary_max")
    if lo is None and hi is None:
        return None, None
    try:
        lo = int(float(lo)) if lo not in (None, 0) else None
        hi = int(float(hi)) if hi not in (None, 0) else None
    except (TypeError, ValueError):
        return None, None
    return lo, hi


SALARY_RE = re.compile(
    r"(?:£|\$|€)\s?(\d{1,3}(?:[,.]\d{3})*(?:\.\d{1,2})?|\d{4,6})"
    r"(?:\s?(?:-|–|to)\s?(?:£|\$|€)?\s?(\d{1,3}(?:[,.]\d{3})*(?:\.\d{1,2})?|\d{4,6}))?"
    r"\s?(per\s?(?:hour|hr|annum|year|week|wk|month)|an\s?hour|a\s?year|p/?h|pa)?",
    re.I,
)
CERT_PATTERNS = {
    "forklift": r"\bfork ?lift\b|counterbalance|reach truck",
    "hgv": r"\bhgv\b|\blgv\b|cat ?c\b|class 2",
    "first aid": r"first ?aid",
    "dbs": r"\bdbs\b|enhanced dbs|safeguarding",
    "cscs": r"\bcscs\b",
    "food hygiene": r"food hygiene|level 2 food",
    "sia": r"\bsia\b|door supervisor",
    "driving licence": r"full (?:uk )?driving licen[cs]e|clean licence",
}
SCHEDULE_PATTERNS = {
    "nights": r"\bnight(s|shift)?\b",
    "weekends": r"\bweekend(s)?\b",
    "part-time": r"\bpart[- ]time\b",
    "full-time": r"\bfull[- ]time\b",
    "early starts": r"\bearly (shift|start|morning)s?\b|\b(5|6) ?am\b|\bdawn\b",
    "flexible": r"\bflexible (hours|working)\b|\bshifts?\b",
}
SKILL_VOCAB = [
    "warehouse", "picking", "packing", "stock control", "inventory", "forklift",
    "customer service", "call centre", "telesales", "excel", "admin", "reception",
    "cleaning", "catering", "kitchen", "barista", "care", "support worker",
    "driving", "delivery", "logistics", "health and safety", "team leader",
    "till", "merchandising", "assembly", "quality control", "safety", "sales",
    "data entry", "scheduling", "payroll", "bookkeeping", "cash handling",
    "manual handling", "attention to detail", "teamwork",
]

# "not required" language around a requirement. Marketplaces write this a lot
# ("no forklift needed", "forklift an advantage", "DBS preferred"), and treating
# those as hard requirements is the single biggest source of junk gaps.
NEGATION_BEFORE = re.compile(
    r"\b(no|not|without|don'?t need|doesn'?t need|isn'?t|is not|nor)\b[^.\n]{0,24}$", re.I)
SOFT_AFTER = re.compile(
    r"^[^.\n]{0,40}\b(preferred|advantage|advantageous|desirable|nice to have|"
    r"beneficial|a plus|bonus|helpful|not essential|not required|training given|"
    r"can be trained|or equivalent)\b", re.I)


def extract_salary(text: str) -> tuple[int | None, int | None, str]:
    """Return (min, max, period) annualised where the period is unambiguous."""
    m = SALARY_RE.search(text or "")
    if not m:
        return None, None, "year"

    unit = re.sub(r"\s+", "", (m.group(3) or "").lower())
    raw_lo = (m.group(1) or "").strip()
    hourly = any(k in unit for k in ("hour", "hr", "p/h", "pa")) or \
        (not unit and bool(re.fullmatch(r"\d{1,3}\.\d{1,2}", raw_lo)))
    # "£12.50" with no unit is an hourly rate; "£12,500" is annual

    def num(value: str | None) -> float | None:
        if not value:
            return None
        text_value = value.strip()
        # "12.50" with an hourly period (explicit or implied) is a decimal rate
        if hourly and re.fullmatch(r"\d{1,4}(?:\.\d{1,2})?", text_value):
            return float(text_value)
        return float(text_value.replace(",", ""))

    lo, hi = num(m.group(1)), num(m.group(2))
    raw_period = (m.group(3) or "").lower()
    if hourly or "hour" in raw_period or "hr" in raw_period:
        period = "hour"
    elif "week" in raw_period or "wk" in raw_period:
        period = "week"
    elif "month" in raw_period:
        period = "month"
    else:
        period = "year"
    if period == "hour":
        lo = int(round(lo * 1920)) if lo else None
        hi = int(round(hi * 1920)) if hi else None
        period = "year"
    elif period == "week":
        lo = lo * 48 if lo else None
        hi = hi * 48 if hi else None
        period = "year"
    elif period == "month":
        lo = lo * 12 if lo else None
        hi = hi * 12 if hi else None
        period = "year"
    return (int(lo) if lo else None), (int(hi) if hi else None), period


def mention_strength(text: str, start: int, end: int) -> str:
    """Classify a mention as 'required', 'preferred', or 'excluded'."""
    before = text[max(0, start - 30):start]
    after = text[end:end + 50]
    if NEGATION_BEFORE.search(before):
        return "excluded"
    if SOFT_AFTER.search(after):
        return "preferred"
    return "required"


def extract_requirements(text: str, vocab: dict[str, str]) -> tuple[list[str], list[str]]:
    """Return (required, preferred) for a vocabulary of {name: regex}."""
    lowered = text or ""
    required: list[str] = []
    preferred: list[str] = []
    for name, pattern in vocab.items():
        found_any = False
        for m in re.finditer(pattern, lowered, re.I):
            found_any = True
            strength = mention_strength(lowered, m.start(), m.end())
            if strength == "excluded":
                continue
            if strength == "preferred":
                if name not in preferred:
                    preferred.append(name)
            elif name not in required:
                required.append(name)
            break_at = None
        if not found_any:
            continue
    required = [r for r in required if r not in preferred] if not required else required
    return required, [p for p in preferred if p not in required]


def extract_skills(text: str) -> list[str]:
    req, _pref = extract_requirements(
        text, {name: rf"\b{re.escape(name)}\b" for name in SKILL_VOCAB})
    return req


def extract_certifications(text: str) -> list[str]:
    req, _pref = extract_requirements(text, CERT_PATTERNS)
    return req


def extract_preferred_certifications(text: str) -> list[str]:
    _req, pref = extract_requirements(text, CERT_PATTERNS)
    return pref


def extract_preferred_skills(text: str) -> list[str]:
    _req, pref = extract_requirements(
        text, {name: rf"\b{re.escape(name)}\b" for name in SKILL_VOCAB})
    return pref


def extract_schedule(text: str) -> str:
    """Advert-side shift fingerprint (what the role actually offers)."""
    t = normalize_text(text)
    found = [name for name, pattern in SCHEDULE_PATTERNS.items() if re.search(pattern, t)]
    return ", ".join(sorted(found))


def city_from_any(value: str) -> str:
    v = normalize_text(value)
    for city in CITY_COORDS:
        if city in v:
            return city
    parts = [p.strip() for p in re.split(r"[,|]", v) if p.strip()]
    return parts[0] if parts else v


# Words that decorate a posting rather than describe the work. They must not be
# part of vacancy identity, because marketplaces add and remove them freely.
IDENTITY_NOISE = re.compile(
    r"\b(immediate start|starting immediately|start asap|asap|urgently|urgent|"
    r"new|now hiring|hiring now|apply now|great opportunity|excellent opportunity|"
    r"full time|full-time|part time|part-time|flexible|ongoing|permanent|"
    r"temporary|temp|contract)\b", re.I)


SHIFT_TOKENS = ("night", "early", "late", "weekend", "sunday", "evening", "morning")


def title_identity(value: str | None) -> str:
    """Order-insensitive title key: 'Nights Warehouse Operative' == 'Warehouse Operative (Nights)'.

    Marketplaces reword titles between runs ("Warehouse Operative (Nights)" ->
    "Nights Warehouse Operative - Immediate Start"). `title_key` dropped bracketed
    and dashed noise, but word *order* still changed the hash — and so did
    marketing wording such as "Immediate Start". Either produced a new job id, and
    therefore a second match against the same vacancy on the next daily sweep.

    Here the brackets are *unwrapped* rather than discarded (so a shift word moves
    into the token set instead of vanishing), seniority/ref noise is stripped as
    before, marketing phrases are dropped, and the remaining tokens are sorted.
    """
    v = normalize_text(value)
    v = re.sub(r"[\(\)\[\]]", " ", v)                      # unwrap (Nights) / [Nights]
    v = re.sub(r"[-–|/,]", " ", v)                            # dashes/commas are decoration
    v = re.sub(r"\b(m/f/d|h/f|ref|job id)\b", " ", v)
    v = re.sub(r"\b(senior|sr|junior|jr|lead|trainee|apprentice)\b", " ", v)
    v = IDENTITY_NOISE.sub(" ", v)
    return " ".join(sorted(v.split()))


def _title_variants(value: str | None) -> set[str]:
    """Every defensible reading of a title, used when merging across days."""
    raw = str(value or "")
    variants = {title_identity(raw)}
    # keep the pre-change reading too, so a row written by an older build is found
    variants.add(" ".join(sorted(title_key(raw).split())))
    return {v for v in variants if v}


def titles_merge(a: str | None, b: str | None) -> bool:
    """True when two titles plausibly name the same vacancy after provider edits.

    Deliberately conservative: an exact token match, a multi-word core plus only
    shift-word differences ('warehouse operative' vs 'nights warehouse operative'),
    or a near-identical string. 'Cleaner' and 'Night Cleaner' stay distinct — a
    single generic word plus a shift is a different shift pattern, not a typo.
    """
    for x in _title_variants(a):
        for y in _title_variants(b):
            if x == y:
                return True
            tx, ty = set(x.split()), set(y.split())
            core = tx & ty
            if len(core) >= 2 and (tx ^ ty) <= set(SHIFT_TOKENS):
                return True
            if core and difflib.SequenceMatcher(None, x, y).ratio() >= 0.90:
                return True
    return False


def job_fingerprint(employer: str, title: str, city: str) -> str:
    """Stable vacancy identity: employer + order-insensitive title + city.

    Must not depend on anything a marketplace edits freely (description, url,
    posting date, salary, title decoration). Changing this function changes every
    job_id, so it is covered by an explicit regression test.
    """
    return stable_hash(employer, title_identity(title), city, length=16)


def job_identity(employer: str, title: str, city: str) -> str:
    """Cross-run lookup key stored on the Job, so a later run can find the row
    again even when the provider re-worded the title (see `upsert_job`)."""
    return f"{normalize_text(employer)}|{title_identity(title)}|{normalize_text(city)}"


def _job_id(fingerprint: str) -> str:
    return f"job_{fingerprint[:10]}"


def normalize_adzuna(raw: dict[str, Any], *, country: str = "gb") -> dict[str, Any]:
    loc = raw.get("location") or {}
    area = loc.get("area") or []
    city = city_from_any(str(area[-1] if area else loc.get("display_name", "")))
    lo, hi = _salary_from_adzuna(raw)
    text = f"{raw.get('title','')} {raw.get('description','')}"
    if lo is None and hi is None:
        lo, hi, _ = extract_salary(text)
    return {
        "source": "adzuna",
        "source_job_id": str(raw.get("id", "")),
        "title": raw.get("title", ""),
        "employer_name": (raw.get("company") or {}).get("display_name", "Unknown employer"),
        "location_city": city,
        "location_region": str(area[0]) if area else "",
        "postcode": str(loc.get("postcode", "") or ""),
        "lat": loc.get("latitude"),
        "lon": loc.get("longitude"),
        "description": re.sub(r"<[^>]+>", " ", str(raw.get("description", ""))),
        "url": raw.get("redirect_url", ""),
        "salary_min": lo,
        "salary_max": hi,
        "salary_currency": CURRENCY_BY_COUNTRY.get(country, "GBP"),
        "contract_type": str(raw.get("contract_time") or raw.get("contract_type") or ""),
        "posted_at": str(raw.get("created", "")),
        "raw": raw,
    }


def normalize_jooble(raw: dict[str, Any]) -> dict[str, Any]:
    text = f"{raw.get('title','')} {raw.get('snippet','')}"
    lo, hi, _ = extract_salary(str(raw.get("salary", "")))
    return {
        "source": "jooble",
        "source_job_id": str(raw.get("id", "")),
        "title": raw.get("title", ""),
        "employer_name": raw.get("company") or "Unknown employer",
        "location_city": city_from_any(
            raw.get("location", {}).get("display_name", "")
            if isinstance(raw.get("location"), dict) else str(raw.get("location", ""))),
        "location_region": "",
        "postcode": "",
        "lat": None,
        "lon": None,
        "description": re.sub(r"<[^>]+>", " ", str(raw.get("snippet", ""))),
        "url": raw.get("link", ""),
        "salary_min": lo,
        "salary_max": hi,
        "salary_currency": CURRENCY_BY_COUNTRY.get("gb", "GBP"),
        "contract_type": str(raw.get("type", "")),
        "posted_at": str(raw.get("updated", "")),
        "raw": raw,
    }


def normalize_demo(raw: dict[str, Any]) -> dict[str, Any]:
    """Fixture rows are already close to our schema; fill the derived fields."""
    loc = raw.get("location") or {}
    if not isinstance(loc, dict):
        return {
            "source": raw.get("source", "demo_feed"),
            "source_job_id": str(raw.get("id", "")),
            "title": raw.get("title", ""),
            "employer_name": (raw.get("company") or {}).get("display_name", "")
            if isinstance(raw.get("company"), dict) else str(raw.get("company") or ""),
            "location_city": city_from_any(str(loc)),
            "location_region": "", "postcode": "", "lat": None, "lon": None,
            "description": re.sub(r"<[^>]+>", " ", str(raw.get("description")
                                                        or raw.get("snippet", ""))),
            "url": raw.get("redirect_url") or raw.get("link", ""),
            "salary_min": raw.get("salary_min"),
            "salary_max": raw.get("salary_max"),
            "salary_currency": raw.get("salary_currency", "GBP"),
            "contract_type": str(raw.get("contract_time") or raw.get("type") or ""),
            "posted_at": str(raw.get("created") or raw.get("updated") or ""),
            "raw": raw,
        }
    text = f"{raw.get('title','')} {raw.get('description','')}"
    lo, hi = raw.get("salary_min"), raw.get("salary_max")
    if lo is None and hi is None:
        lo, hi, _ = extract_salary(text)
    city = city_from_any(str(loc.get("display_name") or loc.get("area") or ""))
    coords = CITY_COORDS.get(city)
    return {
        "source": raw.get("source", "demo_feed"),
        "source_job_id": str(raw.get("id", "")),
        "title": raw.get("title", ""),
        "employer_name": raw.get("company", {}).get("display_name", "Unknown employer"),
        "location_city": city,
        "location_region": str((loc.get("area") or [""])[0]),
        "postcode": str(loc.get("postcode", "")),
        "lat": loc.get("latitude") or (coords[0] if coords else None),
        "lon": loc.get("longitude") or (coords[1] if coords else None),
        "description": re.sub(r"<[^>]+>", " ", str(raw.get("description", ""))),
        "url": raw.get("redirect_url", ""),
        "salary_min": lo,
        "salary_max": hi,
        "salary_currency": raw.get("salary_currency", "GBP"),
        "contract_type": str(raw.get("contract_time", "")),
        "posted_at": str(raw.get("created", "")),
        "raw": raw,
    }


def to_job(normalized: dict[str, Any]) -> Job:
    """normalized per-source dict -> canonical Job with derived matching fields."""
    text = f"{normalized['title']} {normalized['description']}"
    fp = job_fingerprint(normalized["employer_name"], normalized["title"],
                         normalized["location_city"])
    return Job(
        job_id=_job_id(fp),
        title=normalized["title"],
        normalized_title=title_key(normalized["title"]),
        employer_name=normalized["employer_name"] or "Unknown employer",
        location_city=normalized["location_city"] or "",
        location_region=normalized.get("location_region", ""),
        postcode=normalized.get("postcode", ""),
        lat=normalized.get("lat"),
        lon=normalized.get("lon"),
        description=normalized["description"][:6000],
        url=normalized.get("url", ""),
        source=normalized["source"],
        source_job_id=normalized.get("source_job_id", ""),
        sources=[normalized["source"]],
        source_ids={normalized["source"]: str(normalized.get("source_job_id", ""))},
        salary_min=normalized.get("salary_min"),
        salary_max=normalized.get("salary_max"),
        salary_currency=normalized.get("salary_currency", "GBP"),
        contract_type=normalized.get("contract_type", ""),
        schedule=extract_schedule(text),
        hours_per_week=40 if re.search(r"full[- ]time", text, re.I) else None,
        required_skills=extract_skills(text),
        required_certifications=extract_certifications(text),
        preferred_skills=extract_preferred_skills(text),
        preferred_certifications=extract_preferred_certifications(text),
        required_languages=["english"] if re.search(r"\benglish\b", text, re.I) else [],
        posted_at=normalized.get("posted_at", ""),
        dedupe_fingerprint=fp,
        job_identity=job_identity(normalized["employer_name"], normalized["title"],
                                  normalized["location_city"]),
        seen_at=now_iso(),
    )


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return round(2 * 6371.0 * math.asin(math.sqrt(h)), 2)


# --------------------------------------------------------------------------- #
# Cross-source dedupe
# --------------------------------------------------------------------------- #
@dataclass
class DedupeConfig:
    title_fuzzy_threshold: float = 0.86
    distance_km_max: float = 25.0
    salary_tolerance_pct: float = 0.02

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None) -> "DedupeConfig":
        cfg = cfg or {}
        return cls(
            title_fuzzy_threshold=float(cfg.get("title_fuzzy_threshold", 0.86)),
            distance_km_max=float(cfg.get("distance_km_max", 25)),
            salary_tolerance_pct=float(cfg.get("salary_tolerance_pct", 0.02)),
        )


def _salary_compatible(a: Job, b: Job, tol: float) -> bool:
    if not (a.salary_mid and b.salary_mid):
        return True
    diff = abs(a.salary_mid - b.salary_mid) / max(a.salary_mid, b.salary_mid)
    return diff <= max(tol, 0.05)


def _same_place(a: Job, b: Job) -> bool:
    if a.location_city and b.location_city and a.location_city == b.location_city:
        return True
    if a.lat and b.lat and a.lon and b.lon:
        return haversine_km((a.lat, a.lon), (b.lat, b.lon)) <= 25
    return False


def is_duplicate(a: Job, b: Job, cfg: DedupeConfig) -> bool:
    if a.dedupe_fingerprint and a.dedupe_fingerprint == b.dedupe_fingerprint:
        return True
    if normalize_text(a.employer_name) != normalize_text(b.employer_name):
        return False
    ratio = difflib.SequenceMatcher(None, a.normalized_title, b.normalized_title).ratio()
    if ratio < cfg.title_fuzzy_threshold:
        return False
    return _same_place(a, b) and _salary_compatible(a, b, cfg.salary_tolerance_pct)


def merge_jobs(primary: Job, other: Job) -> Job:
    """Keep the richest record, union the provenance."""
    primary.sources = sorted(set(primary.sources) | set(other.sources or [other.source]))
    primary.source_ids = {**(primary.source_ids or {}), **(other.source_ids or {})}
    if len(other.description) > len(primary.description):
        primary.description = other.description
    for attr in ("salary_min", "salary_max", "postcode", "lat", "lon", "url", "posted_at"):
        if not getattr(primary, attr) and getattr(other, attr):
            setattr(primary, attr, getattr(other, attr))
    primary.required_skills = sorted(set(primary.required_skills) | set(other.required_skills))
    primary.required_certifications = sorted(
        set(primary.required_certifications) | set(other.required_certifications))
    primary.schedule = ", ".join(sorted(
        set(filter(None, (primary.schedule + ", " + other.schedule).split(", ")))))
    primary.job_id = _job_id(primary.dedupe_fingerprint)
    return primary


def dedupe(jobs: Iterable[Job], cfg: DedupeConfig | None = None
           ) -> tuple[list[Job], dict[str, Any]]:
    """Collapse cross-source duplicates. Returns (unique_jobs, report)."""
    cfg = cfg or DedupeConfig()
    jobs = list(jobs)
    unique: list[Job] = []
    merged_pairs: list[dict[str, str]] = []
    for job in jobs:
        match: Job | None = None
        for existing in unique:
            if is_duplicate(existing, job, cfg):
                match = existing
                break
        if match is None:
            unique.append(job)
        else:
            merged_pairs.append({
                "kept_job_id": match.job_id,
                "kept_source": match.source,
                "merged_source": job.source,
                "merged_title": job.title,
                "merged_employer": job.employer_name,
            })
            merge_jobs(match, job)
    report = {
        "input": len(jobs),
        "unique": len(unique),
        "merged": len(merged_pairs),
        "merges": merged_pairs,
    }
    return unique, report
