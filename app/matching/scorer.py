"""Transparent job-matching scorer.

Produces a 0–100 score from six weighted dimensions, each with human-readable
reasons and explicit gaps. The agent only ever *recommends*; the specialist
decides (spec §9). Every number below is explainable in a sentence, which is
what makes the output auditable.

Dimensions and default weights (config: matching.weights)
  skills          0.35   fraction of the role's required skills the client has
  location        0.15   commute feasibility from the client's town + transport
  schedule        0.15   availability / shift constraints vs the advertised pattern
  certifications  0.15   required certs held; "1 away" detection
  salary          0.10   expectation vs advertised band
  language        0.10   required languages spoken
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable

from app.connectors.jobs import CITY_COORDS, haversine_km
from app.core.models import (
    Client, DimensionScore, Job, Match, normalize_text, parse_csv, stable_hash, now_iso,
)

log = logging.getLogger("jpa.matching")

BAND_THRESHOLDS = ((85, "excellent"), (70, "strong"), (55, "possible"), (0, "stretch"))


@dataclass
class MatchConfig:
    weights: dict[str, float]
    min_score_to_store: float = 35
    min_score_to_alert: float = 60
    min_score_auto_shortlist: float = 78
    certification_gap_band: float = 20
    max_commute_minutes: int = 60
    preferred_commute_minutes: int = 35
    salary_tolerance_pct: float = 0.12
    required_language_penalty: float = 25
    synonyms: dict[str, list[str]] | None = None
    rounding: int = 1

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "MatchConfig":
        m = cfg.get("matching", cfg) if "matching" in cfg else cfg
        m = m or {}
        commute = m.get("commute", {}) or {}
        return cls(
            weights={k: float(v) for k, v in (m.get("weights") or {}).items()},
            min_score_to_store=float((m.get("thresholds") or {}).get("min_score_to_store", 35)),
            min_score_to_alert=float((m.get("thresholds") or {}).get("min_score_to_alert", 60)),
            min_score_auto_shortlist=float(
                (m.get("thresholds") or {}).get("min_score_auto_shortlist", 78)),
            certification_gap_band=float(
                (m.get("thresholds") or {}).get("certification_gap_band", 20)),
            max_commute_minutes=int(commute.get("max_commute_minutes", 60)),
            preferred_commute_minutes=int(commute.get("preferred_commute_minutes", 35)),
            salary_tolerance_pct=float((m.get("salary") or {}).get("tolerance_pct", 0.12)),
            required_language_penalty=float(m.get("language", {}).get("required_language_penalty", 25)),
            synonyms=(m.get("skills") or {}).get("synonyms", {}) or {},
            rounding=int(m.get("rounding", 1)),
        )


# --------------------------------------------------------------------------- #
# Skill normalisation
# --------------------------------------------------------------------------- #
def _canonical_tokens(term: str, synonyms: dict[str, list[str]]) -> set[str]:
    t = normalize_text(term)
    tokens = {t}
    for canon, variants in synonyms.items():
        group = {normalize_text(canon)} | {normalize_text(v) for v in variants}
        if any(v and (v in t or t in v) for v in group):
            tokens |= group
    return {x for x in tokens if x}


def skills_overlap(client_terms: Iterable[str], job_terms: Iterable[str],
                   synonyms: dict[str, list[str]]) -> tuple[set[str], set[str]]:
    """Return (matched, missing) in the job's vocabulary."""
    job_list = [normalize_text(j) for j in job_terms if str(j).strip()]
    client_tokens: set[str] = set()
    for term in client_terms:
        client_tokens |= _canonical_tokens(term, synonyms)
    matched, missing = set(), set()
    for job_term in job_list:
        job_tokens = _canonical_tokens(job_term, synonyms)
        if job_tokens & client_tokens:
            matched.add(job_term)
        elif any(jt in ct or ct in jt for jt in job_tokens for ct in client_tokens if len(ct) > 2):
            matched.add(job_term)
        else:
            missing.add(job_term)
    return matched, missing


def _band(score: float) -> str:
    for threshold, name in BAND_THRESHOLDS:
        if score >= threshold:
            return name
    return "stretch"


# --------------------------------------------------------------------------- #
# Scorer
# --------------------------------------------------------------------------- #
class JobScorer:
    def __init__(self, cfg: MatchConfig) -> None:
        self.cfg = cfg

    # ---- dimension: skills -------------------------------------------------
    def score_skills(self, client: Client, job: Job) -> DimensionScore:
        weight = self.cfg.weights.get("skills", 0.35)
        required = job.required_skills or []
        if not required:
            # derive a weak signal from the description when extraction found nothing
            matched, missing = skills_overlap(client.skills, [job.normalized_title], self.cfg.synonyms or {})
            if matched:
                return DimensionScore("skills", weight, 70.0, 70.0 * weight,
                                      [f"Title aligns with client skill '{next(iter(matched))}'"],
                                      [])
            return DimensionScore("skills", weight, 45.0, 45.0 * weight,
                                  ["No explicit skill requirements in the advert"],
                                  ["Advert lists no skills — verify with employer"])
        matched, missing = skills_overlap(client.skills, required, self.cfg.synonyms or {})
        coverage = len(matched) / len(required)
        # part-marks for adjacent experience
        if missing and client.skills:
            fuzzy, _ = skills_overlap(client.skills, missing, self.cfg.synonyms or {})
            if fuzzy:
                coverage = min(1.0, coverage + 0.4 * len(fuzzy) / len(required))
        score = round(coverage * 100, self.cfg.rounding)
        reasons = []
        if matched:
            reasons.append(f"matches {len(matched)}/{len(required)} required skills "
                           f"({', '.join(sorted(matched))})")
        gaps = [f"no evidence of '{m}'" for m in sorted(missing)]
        if not missing and matched:
            reasons.append("meets every listed skill requirement")
        return DimensionScore("skills", weight, score, score * weight, reasons, gaps)

    # ---- dimension: location ----------------------------------------------
    def _estimate_commute(self, client: Client, job: Job) -> tuple[float | None, str]:
        """Return (minutes, how) where how explains the estimate's basis."""
        client_city = normalize_text(client.location)
        job_city = normalize_text(job.location_city)
        if client_city and job_city and client_city == job_city:
            return 15.0, f"both in {client.location.title()}"
        client_coords = CITY_COORDS.get(client_city)
        job_coords = (job.lat, job.lon) if job.lat and job.lon else CITY_COORDS.get(job_city)
        if client_coords and job_coords:
            km = haversine_km(client_coords, (job_coords[0], job_coords[1]))
            return round(km * 1.6 + 8, 1), f"~{km:.0f} km straight-line"
        if client.postcode and job.postcode and client.postcode[:4] == job.postcode[:4]:
            return 20.0, "same postcode district"
        return None, "location unknown"

    def score_location(self, client: Client, job: Job) -> DimensionScore:
        weight = self.cfg.weights.get("location", 0.15)
        minutes, how = self._estimate_commute(client, job)
        transport = [normalize_text(t) for t in client.transport]
        has_own_transport = any("car" in t for t in transport)
        limit = client.max_commute_minutes or self.cfg.max_commute_minutes
        reasons, gaps = [], []

        if minutes is None:
            score = 55.0
            gaps.append(f"commute to {job.location_city or 'unknown location'} could not be "
                        f"estimated — confirm with client")
            reasons.append("location data incomplete; neutral score applied")
        elif minutes <= min(limit, self.cfg.preferred_commute_minutes):
            score = 100.0 if has_own_transport else 92.0
            reasons.append(f"commute ≈{minutes:.0f} min ({how}) — inside preferred "
                           f"{self.cfg.preferred_commute_minutes} min")
        elif minutes <= limit:
            score = 80.0 if has_own_transport else 70.0
            reasons.append(f"commute ≈{minutes:.0f} min ({how}) — acceptable against a "
                           f"{limit} min limit")
            if not has_own_transport:
                gaps.append("no own car — public transport adds time to this journey")
        else:
            score = max(0.0, 60 - (minutes - limit) * 1.5)
            gaps.append(f"commute ≈{minutes:.0f} min exceeds the client's {limit} min limit")
        if not transport:
            gaps.append("no transport answer on file — commute assumption unverified")
        return DimensionScore("location", weight, round(score, 2), round(score * weight, 3),
                              reasons, gaps)

    # ---- dimension: schedule ----------------------------------------------
    SHIFT_PATTERNS = {
        "nights": r"\bnight(s| shift| work)?\b",
        "weekends": r"\bweekend(s| work| shifts?)?\b",
        "part-time": r"\bpart[- ]time\b",
        "full-time": r"\bfull[- ]time\b",
        "early starts": r"\bearly (shift|start|morning)s?\b|\b(5|6) ?am\b",
        "sunday": r"\bsunday(s)?\b",
        "rotating": r"\brota(ting|s|tional)\b",
        "weekdays": r"\bweekdays?\b|\bmon(day)?\s*(?:-|to|–)\s*fri(day)?\b",
    }
    FLEX_WORDS = (r"\b(flexible (hours|working|shifts?)|shift work|various shifts|"
                  r"any shift|rotating (shifts?|rota))\b")
    # negation of a shift pattern inside the ADVERT, e.g. "no weekends"
    ADVERT_NEG = re.compile(
        r"\b(no|not|none|without|never)\b[^.\n]{0,18}\b(weekend|night|sunday|"
        r"shift work|late)s?\b", re.I)
    CONSTRAINT_NEG = re.compile(
        r"\b(no|not|can'?t|cannot|unable|avoid|never)\b[^.\n]{0,18}\b"
        r"(weekend|night|sunday|late|early)s?\b", re.I)

    def _tokens(self, text: str) -> set[str]:
        t = normalize_text(text)
        return {label for label, pattern in self.SHIFT_PATTERNS.items()
                if re.search(pattern, t)}

    def _advert_offers(self, job: Job) -> set[str]:
        text = normalize_text(f"{job.schedule} {job.contract_type} "
                              f"{job.description[:1500]}")
        offers = {label for label, pattern in self.SHIFT_PATTERNS.items()
                  if re.search(pattern, text)}
        for m in self.ADVERT_NEG.finditer(text):
            for label in list(offers):
                if label.rstrip("s") in normalize_text(m.group(0)):
                    offers.discard(label)
        if re.search(self.FLEX_WORDS, text):
            offers.add("flexible")
        return offers

    def _client_wants(self, client: Client) -> tuple[set[str], set[str]]:
        """Return (wants, avoids). `avoids` comes from explicit "no X" constraint text."""
        raw = normalize_text(client.schedule_constraints)
        wants = self._tokens(raw)
        avoids: set[str] = set()
        for m in self.CONSTRAINT_NEG.finditer(raw):
            for label in self.SHIFT_PATTERNS:
                if label.rstrip("s") in normalize_text(m.group(0)):
                    avoids.add(label)
                    wants.discard(label)
        for label in ("weekends", "nights", "sunday"):
            if label.rstrip("s") in raw and re.search(
                    rf"\b(no|not|avoid|can'?t|cannot)\b[^.\n]{{0,14}}{label.rstrip('s')}", raw):
                avoids.add(label)
                wants.discard(label)
        # "weekdays only" is a hard exclusion of nights / weekends / Sundays
        if "weekdays" in wants:
            avoids |= {"weekends", "nights", "sunday"}
            wants.discard("weekends")
            wants.discard("nights")
        if "school hours" in raw:
            avoids |= {"nights", "sunday"}
        return wants, avoids

    def score_schedule(self, client: Client, job: Job) -> DimensionScore:
        weight = self.cfg.weights.get("schedule", 0.15)
        offers = self._advert_offers(job)
        wants, avoids = self._client_wants(client)
        reasons, gaps = [], []
        conflicts: list[str] = []

        if offers & avoids:
            conflicts.extend(f"advert offers {label}, which the client asked to avoid"
                             for label in sorted(offers & avoids))
        contract = normalize_text(f"{job.contract_type} {job.title}")
        if ("part-time" in contract and "full-time" in wants and "part-time" not in wants) \
                or ("full-time" in contract and "part-time" in wants and "full-time" not in wants):
            conflicts.append(f"advert is {'part' if 'part-time' in contract else 'full'}-time "
                             f"but the client needs the other pattern")
        if "early starts" in wants and "full-time" in contract and \
                "school hours" in normalize_text(client.schedule_constraints):
            conflicts.append("full-time role cannot fit the client's school-hours constraint")

        overlap = offers & wants
        if conflicts:
            score = 25.0
            gaps.extend(f"schedule conflict: {c}" for c in conflicts)
        elif overlap:
            score = 95.0
            reasons.append("advertised pattern matches the client's preferences "
                           f"({', '.join(sorted(overlap))})")
        elif not offers:
            score = 60.0
            gaps.append("shift pattern not stated in the advert — confirm before submitting")
        elif "flexible" in offers:
            score = 85.0
            reasons.append("advert offers flexible/shift working, which can accommodate the "
                           "client's constraints")
        else:
            score = 72.0
            reasons.append("no direct conflict between the advertised pattern "
                           f"({', '.join(sorted(offers))}) and the client's constraints")
        if not client.availability:
            gaps.append("availability missing from intake")
        if offers and offers <= {"nights", "early starts", "full-time"} and "nights" not in wants:
            gaps.append("nights-based shift pattern — confirm the client will work nights")
        if "weekends" in offers and "weekends" not in wants and "weekends" not in avoids:
            gaps.append("involves weekend work — confirm availability")
        return DimensionScore("schedule", weight, score, round(score * weight, 3),
                              reasons, gaps)

    # ---- dimension: certifications ----------------------------------------
    def score_certifications(self, client: Client, job: Job) -> DimensionScore:
        weight = self.cfg.weights.get("certifications", 0.15)
        required = [normalize_text(c) for c in job.required_certifications or []]
        held = [normalize_text(c) for c in client.certifications or []]
        if not required:
            return DimensionScore("certifications", weight, 100.0, weight * 100,
                                  ["no certifications required by the advert"], [])
        missing = []
        for req in required:
            if not any(held_term and (held_term in req or req in held_term) for held_term in held):
                missing.append(req)
        score = round(100 * (len(required) - len(missing)) / len(required), 2)
        reasons = []
        if len(missing) < len(required):
            reasons.append(f"holds {len(required) - len(missing)}/{len(required)} required "
                           f"certifications")
        preferred_only = [normalize_text(c) for c in (job.preferred_certifications or [])]
        bonus = [c for c in preferred_only if not any(c in h or h in c for h in held)]
        gaps = [f"missing {m} certification" for m in missing]
        if bonus:
            gaps.append(f"'{bonus[0]}' is listed as preferred, not required")
        if len(missing) == 1:
            gaps.append(f"ONE CERTIFICATION AWAY: obtaining '{missing[0]}' would unlock this role")
        return DimensionScore("certifications", weight, score, round(score * weight, 3),
                              reasons, gaps)

    # ---- dimension: salary ------------------------------------------------
    def score_salary(self, client: Client, job: Job) -> DimensionScore:
        weight = self.cfg.weights.get("salary", 0.10)
        expected = client.salary_expectation
        low, high = job.salary_min, job.salary_max
        if not expected:
            return DimensionScore("salary", weight, 65.0, 6.5,
                                  ["client gave no salary expectation — neutral score"],
                                  ["agree a target salary with the client"])
        if not (low or high):
            return DimensionScore("salary", weight, 60.0, 6.0,
                                  ["salary not advertised"],
                                  ["ask the employer for the band before submitting"])
        band_low = low or high or 0
        band_high = high or low or 0
        tol = self.cfg.salary_tolerance_pct
        if band_low <= expected <= band_high:
            score, reasons = 100.0, [f"advertised band £{band_low:,}–£{band_high:,} includes the "
                                     f"client's £{expected:,} expectation"]
        elif band_high > expected:
            score, reasons = 100.0, [f"advertised band up to £{band_high:,} exceeds the client's "
                                     f"£{expected:,} expectation"]
        elif band_high >= expected * (1 - tol):
            score = 85.0
            reasons = [f"band tops out £{band_high:,} — within {int(tol*100)}% of the client's "
                       f"£{expected:,} expectation"]
        else:
            shortfall = (expected - band_high) / expected
            score = max(0.0, 80 - shortfall * 200)
            reasons = [f"band (£{band_low:,}–£{band_high:,}) is {shortfall*100:.0f}% below the "
                       f"client's £{expected:,} expectation"]
        gaps = ([f"salary shortfall of £{expected - band_high:,}"] if band_high < expected * (1 - tol)
                else [])
        return DimensionScore("salary", weight, round(score, 1), round(score * weight, 3),
                              reasons, gaps)

    # ---- dimension: language ----------------------------------------------
    def score_language(self, client: Client, job: Job) -> DimensionScore:
        weight = self.cfg.weights.get("language", 0.10)
        required = [normalize_text(x) for x in (job.required_languages or [])]
        spoken = [normalize_text(x) for x in (client.languages or ["english"])]
        if not required:
            return DimensionScore("language", weight, 100.0, weight * 100,
                                  ["no language requirement stated"], [])
        missing = [r for r in required if not any(r in s or s in r for s in spoken)]
        if not missing:
            return DimensionScore("language", weight, 100.0, weight * 100,
                                  [f"speaks the required language(s): "
                                   f"{', '.join(sorted(required))}"], [])
        score = max(0.0, 100 - self.cfg.required_language_penalty * len(missing))
        return DimensionScore("language", weight, score, round(score * weight, 3),
                              ["language requirement partly met"],
                              [f"advert requires {m}, not on the client's language list"
                               for m in missing])

    # ---- aggregate ---------------------------------------------------------
    def score(self, client: Client, job: Job, *, run_id: str = "") -> Match:
        dims = [
            self.score_skills(client, job),
            self.score_location(client, job),
            self.score_schedule(client, job),
            self.score_certifications(client, job),
            self.score_salary(client, job),
            self.score_language(client, job),
        ]
        total = sum(d.score * d.weight for d in dims)
        total = round(min(100.0, max(0.0, total)), self.cfg.rounding)

        cert_dim = next(d for d in dims if d.name == "certifications")
        missing_certs = [g.replace("missing ", "").replace(" certification", "")
                         for g in cert_dim.gaps if g.startswith("missing ")]
        # "1 certification away": exactly one missing cert AND closing that gap
        # would move the total by the configured band or less.
        cert_lift = (100 - cert_dim.score) * cert_dim.weight
        one_away = bool(missing_certs) and len(missing_certs) == 1 and \
            cert_lift <= self.cfg.certification_gap_band and total >= self.cfg.min_score_to_store

        reasons: list[str] = []
        for d in dims:
            reasons.extend(f"{d.name}: {r}" for r in d.reasons)
        gaps: list[str] = []
        for d in dims:
            gaps.extend(f"{d.name}: {g}" for g in d.gaps)
        if one_away:
            reasons.insert(0, f"1 certification away — with '{missing_certs[0]}' this role "
                              f"moves from {total:.0f} to about {min(100, total + cert_lift):.0f}")

        match = Match(
            match_id=f"m_{stable_hash(client.client_id, job.job_id, length=12)}",
            client_id=client.client_id,
            client_code=client.client_code,
            client_name=client.full_name,
            job_id=job.job_id,
            job_title=job.title,
            employer_name=job.employer_name,
            job_url=job.url,
            location=job.location_city,
            score=total,
            band=_band(total),
            dimensions=dims,
            reasons=reasons,
            gaps=gaps,
            missing_certifications=missing_certs,
            certification_away=one_away,
            status="recommended",
            run_id=run_id,
            scored_at=now_iso(),
        )
        return match

    def rank(self, client: Client, jobs: Iterable[Job], *, run_id: str = "",
             top_n: int | None = None) -> list[Match]:
        scored = [self.score(client, job, run_id=run_id) for job in jobs]
        scored = [m for m in scored if m.score >= self.cfg.min_score_to_store]
        scored.sort(key=lambda m: (-m.score, m.job_title))
        return scored[:top_n] if top_n else scored

    # ---- digest for the specialist email ----------------------------------
    @staticmethod
    def digest(matches: list[Match]) -> str:
        lines = []
        for i, m in enumerate(matches, 1):
            lines.append(f"{i}. {m.job_title} — {m.employer_name} ({m.location})  "
                         f"score {m.score:.0f}/100 [{m.band}]")
            for reason in m.reasons[:2]:
                lines.append(f"     + {reason}")
            for gap in m.gaps[:2]:
                lines.append(f"     - {gap}")
            if m.certification_away:
                lines.append(f"     ! 1 certification away: {m.missing_certifications[0]}")
        return "\n".join(lines)
