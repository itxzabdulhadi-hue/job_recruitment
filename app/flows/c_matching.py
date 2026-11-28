"""Flow C — Job Search & Matching.

Triggers: `schedule:daily` (all active clients) AND `client.created` (one client).

Per client:
  1. build a search query from the profile (location, top skills, job types,
     minimum salary from expectation × (1 − tolerance))
  2. query every enabled job source, collecting RAW provider payloads
  3. normalize each source's payload -> canonical Job
  4. dedupe across sources (fingerprint + fuzzy title + place + salary gate)
  5. drop postings for which the client already has a *decided* match unless it
     was declined-and-aged, and skip jobs the client has already been submitted to
  5b. never surface jobs for a client who has not consented to CV sharing — a
     recommendation is only useful if the CV can actually be submitted, and
     scoring a non-consenting client also inflates the match table (this is what
     turned 8 matches into 14 on the next scheduled sweep)
  6. score every remaining job (app.matching.scorer)
  7. persist the top N to the CRM (matches are keyed on client+job, so rescoring
     updates rather than duplicates)
  8. project the Matches/Pipeline tabs to Sheets
  9. alert the specialist with a digest + one-click approval links

The agent never shortlists, contacts or decides on its own: `status` stays
`recommended` and Flow D refuses to send anything without an approval record.
"""
from __future__ import annotations

import logging
from typing import Any

from app.connectors.jobs import (
    DedupeConfig, normalize_adzuna, normalize_demo, normalize_jooble, to_job, dedupe,
)
from app.core.context import AppContext
from app.core.errors import FlowError, RetryableError
from app.core.models import Client, Job, Match, normalize_text, stable_hash
from app.flows.base import FlowResult, FlowRuntime, flow_enabled
from app.flows.sheets_sync import SheetsProjector

log = logging.getLogger("jpa.flow.c")
FLOW = "C_matching"

ACTIVE_STAGES = {"new_intake", "cv_ready", "matching", "shortlisted", "outreach_sent",
                 "interview_scheduled", "interview_complete"}


class MatchingFlow:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.rt = FlowRuntime(ctx)

    # ------------------------------------------------------------------ entry
    def run(self, payload: dict[str, Any]) -> FlowResult:
        client_id = payload.get("client_id")
        reason = payload.get("reason", "scheduled")
        if client_id:
            client = self.ctx.crm.get_client(client_id)
            if not client:
                return FlowResult(FLOW, "", "failed",
                                  error=f"client {client_id} not found")
            day = (payload.get("as_of") or "")[:10]
            key = f"C_matching:{client_id}:{day}" if reason == "scheduled" else \
                f"C_matching:{client_id}:{payload.get('intake_run_id') or stable_hash(client.cv_fingerprint, length=10)}"
        else:
            client = None
            key = f"C_matching:batch:{payload.get('as_of') or payload.get('run_key') or stable_hash(str(payload), length=12)}"

        def body(run_id: str) -> dict[str, Any]:
            return self._execute(run_id, client, reason)

        return self.rt.run(FLOW, reason, key, body,
                           subject_ref=client.client_id if client else "batch",
                           payload=payload,
                           retry_on_failure=flow_enabled(self.ctx, FLOW))

    # -------------------------------------------------------------- execution
    def _execute(self, run_id: str, client: Client | None, reason: str) -> dict[str, Any]:
        candidates = [client] if client else [
            c for c in self.ctx.crm.list_clients() if c.pipeline_stage in ACTIVE_STAGES]
        clients, skipped = self._apply_consent_gate(run_id, candidates)
        counters: dict[str, Any] = {"clients": len(clients), "per_client": [],
                                    "skipped_no_consent": skipped,
                                    "sources_used": [s.name for s in self.ctx.job_sources]}
        alerts: list[tuple[Client, list[Match]]] = []

        for c in clients:
            result = self._match_one(run_id, c)
            # the counters travel into the audit log / HTTP response / DLQ: keep
            # them JSON-safe (objects are referenced by id only)
            counters["per_client"].append(
                {k: v for k, v in result.items()
                 if k not in {"matches", "matches_to_alert", "_alert_objects"}})
            if result.get("alert"):
                alerts.append((c, result["_alert_objects"]))
            counters.setdefault("total_new_matches", 0)
            counters["total_new_matches"] += result.get("new_matches", 0)

        # -- Sheets projection ---------------------------------------------
        projector = SheetsProjector(self.ctx)
        counters["sheets"] = {k: v.get("row_count")
                              for k, v in projector.project(["Matches", "Pipeline"]).items()}

        # -- specialist alerts ---------------------------------------------
        sent = 0
        for c, matches in alerts:
            if self._alert_specialist(run_id, c, matches):
                sent += 1
        counters["alerts_sent"] = sent
        counters["result_ref"] = f"matches:{len(clients)}"
        return counters

    # ------------------------------------------------------------ per client
    def _match_one(self, run_id: str, client: Client) -> dict[str, Any]:
        out: dict[str, Any] = {"client_id": client.client_id, "client_code": client.client_code}
        out["duplicates_collapsed"] = self._collapse_duplicate_matches(run_id, client)
        jobs = self._search_and_normalize(client)
        out["raw_results"] = sum(len(v) for v in jobs.values())
        out["per_source"] = {k: len(v) for k, v in jobs.items()}

        all_jobs: list[Job] = []
        for source_name, raw_batch in jobs.items():
            for raw in raw_batch:
                try:
                    all_jobs.append(self._normalize_one(source_name, raw))
                except Exception as exc:  # noqa: BLE001 - one bad row must not kill the run
                    self.ctx.audit.record("matching.normalize_error", entity="job",
                                          status="error",
                                          detail={"source": source_name,
                                                  "error": str(exc)[:200]})
        dedupe_cfg = DedupeConfig.from_config(
            self.ctx.cfg.get("job_apis.normalization.dedupe"))
        unique, report = dedupe(all_jobs, dedupe_cfg)
        out["unique_jobs"] = len(unique)
        out["dedupe_report"] = {"input": report["input"], "unique": report["unique"],
                                "merged": report["merged"]}
        self.ctx.audit.record("matching.dedupe", entity="client", entity_id=client.client_id,
                              detail=out["dedupe_report"])

        # persist jobs (provenance merge happens inside the CRM)
        for job in unique:
            try:
                self.ctx.crm.upsert_job(job)
                if job.employer_name:
                    from app.core.models import Employer
                    self.ctx.crm.upsert_employer(Employer.from_job(
                        f"emp_{stable_hash(job.employer_name, length=10)}", job.to_dict()))
            except Exception as exc:  # noqa: BLE001
                self.ctx.audit.record("matching.persist_job_error", entity="job",
                                      entity_id=job.job_id, status="error",
                                      detail={"error": str(exc)[:200]})

        # exclude jobs already decided for this client
        existing = {m.job_id: m for m in self.ctx.crm.list_matches(client.client_id)}
        candidates = [j for j in unique
                      if not (j.job_id in existing and existing[j.job_id].status in
                              {"approved", "declined", "shared"})]

        top_n = int(self.ctx.cfg.get("flows.C_matching.top_n_per_client", 8))
        ranked = self.ctx.scorer.rank(client, candidates, run_id=run_id, top_n=top_n)
        out["scored"] = len(ranked)
        out["top_score"] = ranked[0].score if ranked else 0

        new_matches: list[Match] = []
        for match in ranked:
            previous = existing.get(match.job_id)
            saved = self.ctx.crm.save_match(match)
            if previous is None:
                new_matches.append(saved)
                self.ctx.audit.record("matching.match_created", entity="match",
                                      entity_id=saved.match_id,
                                      detail={"score": saved.score, "job_title": saved.job_title,
                                              "cert_away": saved.certification_away})
            else:
                self.ctx.audit.record("matching.match_rescored", entity="match",
                                      entity_id=saved.match_id,
                                      detail={"score": saved.score,
                                              "previous_score": previous.score})
        out["matches"] = [m.to_dict() for m in ranked]
        out["match_ids"] = [m.match_id for m in ranked]
        out["new_matches"] = len(new_matches)

        threshold = float(self.ctx.cfg.get("matching.thresholds.min_score_to_alert", 60))
        alertable = [m for m in new_matches if m.score >= threshold]
        out["alert"] = bool(alertable) and bool(
            self.ctx.cfg.get("flows.C_matching.alert_channel", "email"))
        out["matches_to_alert"] = [m.to_dict() for m in alertable]
        out["_alert_objects"] = alertable

        # Stage progression that is a *fact*, not a decision: once we have scored
        # roles the client is in "matching". Shortlisting/placement stay manual.
        if ranked and client.pipeline_stage in {"new_intake", "cv_ready", ""}:
            client = self.ctx.crm.update_client(client.client_id,
                                                {"pipeline_stage": "matching"})
            self.ctx.audit.record("pipeline.advanced", entity="client",
                                  entity_id=client.client_id,
                                  detail={"to": "matching", "auto": True,
                                          "reason": "matches_scored"})
        self.ctx.crm.log_event({
            "entity": "client", "entity_id": client.client_id, "action": "matching_run",
            "run_id": run_id,
            "payload": {"raw": out["raw_results"], "unique": out["unique_jobs"],
                        "scored": out["scored"], "new": out["new_matches"],
                        "top_score": out["top_score"]},
        })
        return out

    # ------------------------------------------------------- eligibility gate
    def _apply_consent_gate(self, run_id: str,
                            clients: list[Client]) -> tuple[list[Client], list[dict[str, str]]]:
        """Only match clients who have consented to CV sharing.

        The consent gate in Flow D already prevents an *unsent* CV from leaking,
        but matching a non-consenting client still wrote rows to the CRM and the
        Matches sheet, and each scheduled sweep re-scored them — which is how the
        match table grew from 8 to 14 between two daily runs. Matching is the
        preparation for sharing, so the gate belongs here too: a client who has
        not consented gets a task explaining what is needed, nothing more.

        Config: `privacy.require_consent_before_sharing` (same flag Flow D reads).
        """
        if not self.ctx.cfg.get("privacy.require_consent_before_sharing", True):
            return clients, []
        eligible: list[Client] = []
        skipped: list[dict[str, str]] = []
        for c in clients:
            if c.consent_share_cv:
                eligible.append(c)
                continue
            skipped.append({"client_id": c.client_id, "client_code": c.client_code,
                            "reason": "no_consent"})
            self.ctx.audit.record("matching.skipped_no_consent", entity="client",
                                  entity_id=c.client_id, detail={"run_id": run_id})
            self.ctx.state.add_task(
                kind="consent_missing",
                title=f"Matching paused — no CV-sharing consent ({c.full_name})",
                detail=("This client has not consented to CV sharing, so they are "
                        "excluded from matching until consent is recorded."),
                subject_ref=c.client_id,
                dedupe_key=f"consent_missing:{c.client_id}")
        return eligible, skipped

    # ------------------------------------------------- stabilise match identity
    def _collapse_duplicate_matches(self, run_id: str, client: Client) -> int:
        """Merge match rows that point at the same vacancy under different job ids.

        Duplicates only exist because a previous build derived `job_id` from the
        literal title, so a provider re-wording created a second job row and a
        second match. Rows carrying a human decision, outreach or an interview are
        left untouched (never silently lose a decision); the rest are deleted and
        the survivor is re-pointed at the canonical job id.
        """
        matches = self.ctx.crm.list_matches(client.client_id)
        jobs = {j.job_id: j for j in self.ctx.crm.list_jobs()}
        protected = {m.match_id for m in self.ctx.crm.list_outreach() if m.match_id}
        for iv in self.ctx.crm.list_interviews():
            protected.add(iv.match_id)

        def rank(m: Match) -> tuple[int, str]:
            """Order candidates so the *most committed* row is the survivor:
            outreach/interview > recorded human decision > status > newest."""
            if m.match_id in protected:
                return (0, m.scored_at or "")
            if self.ctx.state.decision_for(m.match_id) or m.status in {"approved", "declined", "shared"}:
                return (1, m.scored_at or "")
            return (2, m.scored_at or "")

        groups: list[list[Match]] = []
        for m in sorted(matches, key=rank):
            job = jobs.get(m.job_id)
            placed = False
            for group in groups:
                head_job = jobs.get(group[0].job_id)
                same = bool(job and head_job and job.dedupe_fingerprint
                            and job.dedupe_fingerprint == head_job.dedupe_fingerprint)
                if not same and job and head_job:
                    from app.connectors.jobs import titles_merge
                    same = (normalize_text(job.employer_name) == normalize_text(head_job.employer_name)
                            and titles_merge(job.title, head_job.title)
                            and normalize_text(job.location_city) == normalize_text(head_job.location_city))
                if same:
                    group.append(m)
                    placed = True
                    break
            if not placed:
                groups.append([m])

        removed = 0
        for group in groups:
            if len(group) < 2:
                continue
            survivor = next((m for m in group if m.match_id in protected), group[0])
            for dup in group:
                if dup.match_id == survivor.match_id:
                    continue
                if dup.match_id in protected:
                    continue
                if self.ctx.crm.delete_match(dup.match_id):
                    removed += 1
                    self.ctx.audit.record("matching.duplicate_match_removed", entity="match",
                                          entity_id=dup.match_id,
                                          detail={"kept": survivor.match_id,
                                                  "job_id": dup.job_id, "run_id": run_id})
        if removed:
            self.ctx.crm.log_event({
                "entity": "client", "entity_id": client.client_id,
                "action": "matches_deduplicated", "run_id": run_id,
                "payload": {"removed": removed},
            })
        return removed

    # ------------------------------------------------------------- searching
    def _search_and_normalize(self, client: Client) -> dict[str, list[dict[str, Any]]]:
        query = self._build_query(client)
        results: dict[str, list[dict[str, Any]]] = {}
        for source in self.ctx.job_sources:
            try:
                batch = self.rt.with_retry(
                    f"jobapi.{source.name}",
                    lambda s=source: s.search(query),
                    entity="client", entity_id=client.client_id)
                results[source.name] = batch
                self.ctx.audit.record("matching.source_ok", entity="jobapi",
                                      entity_id=source.name,
                                      detail={"query": query, "results": len(batch)})
            except Exception as exc:  # noqa: BLE001 - one API down != flow down
                log.warning("job source %s failed: %s", source.name, exc)
                self.ctx.audit.record("matching.source_error", entity="jobapi",
                                      entity_id=source.name, status="error",
                                      detail={"error": str(exc)[:300]})
                results[source.name] = []
        return results

    @staticmethod
    def _build_query(client: Client) -> dict[str, Any]:
        keywords = " ".join(client.skills[:4])
        if client.preferred_job_types:
            keywords = " ".join(client.preferred_job_types[:2]) + " " + keywords
        salary_floor = None
        if client.salary_expectation:
            salary_floor = int(client.salary_expectation * 0.75)  # search a little wide
        return {
            "what": keywords.strip(),
            "where": client.location,
            "max_days_old": 21,
            "salary_min": salary_floor,
            "full_time": any("full" in t for t in client.schedule_constraints) or None,
            "part_time": any("part" in t for t in client.schedule_constraints) or None,
        }

    @staticmethod
    def _normalize_one(source_name: str, raw: dict[str, Any]) -> Job:
        if source_name == "adzuna":
            return to_job(normalize_adzuna(raw))
        if source_name == "jooble":
            return to_job(normalize_jooble(raw))
        return to_job(normalize_demo(raw))

    # ---------------------------------------------------------------- alerts
    def _alert_specialist(self, run_id: str, client: Client, matches: list[Match]) -> bool:
        if not matches:
            return False
        base = str(self.ctx.cfg.get("app.public_base_url", "")).rstrip("/")
        approval_url = f"{base}/approvals/{client.client_id}"
        outgoing = self.ctx.composer.specialist_match_alert(
            client, matches, run_id=run_id, approval_url=approval_url)
        try:
            sent = self.rt.with_retry(
                "gmail.send.match_alert",
                lambda: self.ctx.mail.send(to=outgoing.to, subject=outgoing.subject,
                                           body=outgoing.body, draft=False,
                                           message_key=outgoing.message_key),
                entity="client", entity_id=client.client_id)
        except Exception as exc:  # noqa: BLE001 - fall back to an in-app task
            log.warning("alert email failed (%s) — opening task instead", exc)
            self.ctx.state.add_task(
                kind="match_alert", title=f"{len(matches)} new matches for {client.full_name}",
                detail="\n".join(f"{m.job_title} — {m.employer_name} ({m.score:.0f})"
                                 for m in matches),
                subject_ref=client.client_id, priority="high",
                dedupe_key=f"match_alert:{run_id}:{client.client_id}")
            return False

        self.ctx.state.add_task(
            kind="approve_matches",
            title=f"Approve {len(matches)} matches for {client.full_name}",
            detail="\n".join(f"{m.match_id}: {m.job_title} — {m.employer_name} "
                             f"({m.score:.0f}/100)" for m in matches),
            subject_ref=client.client_id, priority="high",
            assignee=self.ctx.specialist_email,
            payload={"match_ids": [m.match_id for m in matches],
                     "approval_url": approval_url},
            dedupe_key=f"approve_matches:{client.client_id}:{stable_hash(*(m.match_id for m in matches), length=10)}",
        )
        self.ctx.crm.add_task({
            "kind": "approve_matches", "title": f"Approve matches for {client.client_code}",
            "detail": f"{len(matches)} new matches", "subject_ref": client.client_id,
            "priority": "high", "status": "open",
        })
        self.ctx.audit.record("matching.alert_sent", entity="client",
                              entity_id=client.client_id,
                              detail={"matches": len(matches),
                                      "message_id": sent.get("id"),
                                      "status": sent.get("status")})
        return True
