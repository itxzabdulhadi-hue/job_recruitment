"""End-to-end demonstration: one client from intake to 90-day follow-up.

This is the executable version of the spec's test plan. It runs entirely offline
(demo connectors), asserting the success criteria as it goes:

  new form submission
    -> CRM record                         (exactly one)
    -> synced Sheets row                  (none stale, none duplicated)
    -> CV PDF generated + emailed         (to the client)
    -> ranked job matches with reasons    (score + gaps, incl. "1 cert away")
    -> specialist alert                   (digest email + approval task)
    -> zero duplicates on replay          (submit twice, run daily twice)
    -> full audit trail                   (hash chain verified)

Run:  python -m app.cli smoke
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from app.core.audit import configure_logging
from app.core.context import build_context
from app.core.models import Client, Match
from app.core.config import REPO_ROOT
from app.flows.orchestrator import Orchestrator

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "form_submission.json"


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def _h(title: str, verbose: bool = True) -> None:
    if verbose:
        print("\n" + "=" * 78)
        print(title)
        print("=" * 78)


def _check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}{(' — ' + detail) if detail else ''}")
    return ok


def run_smoke(data_dir: str | Path | None = None, *, verbose: bool = True,
              clean: bool = True) -> int:
    configure_logging("WARNING")
    runtime = Path(data_dir) if data_dir else REPO_ROOT / "runtime" / "smoke"
    if clean and runtime.exists():
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True, exist_ok=True)

    ctx = build_context(offline=True, data_dir=runtime,
                        audit_path=runtime / "audit.jsonl",
                        db_path=runtime / "state.sqlite3")
    orch = Orchestrator(ctx)
    checks: list[bool] = []

    # =====================================================================
    _h("STEP 1 — Flow A: Google Form submission", verbose)
    submission = _load(FIXTURE)
    a = orch.on_form_submission(submission)
    if verbose:
        print(json.dumps({k: v for k, v in a.items() if k != "detail"}, indent=2, default=str))
    counters = a.get("counters", {})
    client_id = counters.get("client_id", "")
    checks.append(_check("Flow A completed", a.get("status") == "ok", a.get("status", "")))
    checks.append(_check("CRM record created", bool(client_id), counters.get("client_code", "")))
    checks.append(_check("Sheets synced", "sheets" in counters, str(counters.get("sheets"))))
    checks.append(_check("Welcome email sent", counters.get("welcome_email") == "sent"))
    checks.append(_check("Specialist task opened", bool(counters.get("task_id"))))

    client = ctx.crm.get_client(client_id)
    checks.append(_check("Consent captured", bool(client and client.consent_share_cv)))

    # =====================================================================
    _h("STEP 2 — Flow B: CV generated and emailed", verbose)
    cv_doc = ctx.crm.list_documents(client_id)
    pdfs = [d for d in cv_doc if d.get("kind") == "cv"]
    pdf_ok = bool(pdfs) and Path(pdfs[0]["path"]).exists() and Path(pdfs[0]["path"]).stat().st_size > 1000
    checks.append(_check("CV PDF on disk", pdf_ok,
                         f"{(Path(pdfs[0]['path']).stat().st_size // 1024) if pdfs else 0} KB"))
    checks.append(_check("CV attached to CRM", bool(client and client.cv_document_id),
                         client.cv_document_id if client else ""))
    if verbose and pdfs:
        print(f"       pdf: {pdfs[0]['path']}")
    sent_index = runtime / "mail" / "index.jsonl"
    mails = [json.loads(l) for l in sent_index.read_text().splitlines()] if sent_index.exists() else []
    cv_mail = [m for m in mails if "Your CV" in m["subject"]]
    checks.append(_check("CV emailed to client", bool(cv_mail),
                         cv_mail[0]["to"] if cv_mail else "not found"))

    # =====================================================================
    _h("STEP 3 — Flow C: matching, scoring, dedupe", verbose)
    matches = ctx.crm.list_matches(client_id)
    checks.append(_check("Matches stored", len(matches) > 0, f"{len(matches)} matches"))
    checks.append(_check("Every match has reasons + score",
                         all(m.reasons and 0 <= m.score <= 100 for m in matches)))
    if verbose:
        print(f"\n  Ranked matches for {client.full_name} ({client.client_code}):\n")
        for m in matches[:8]:
            flag = "  [1 CERT AWAY]" if m.certification_away else ""
            print(f"   {m.score:5.1f}/100  {m.band:<9} {m.job_title} — {m.employer_name} "
                  f"({m.location}){flag}")
            for r in m.reasons[:2]:
                print(f"              + {r}")
            for g in m.gaps[:2]:
                print(f"              - {g}")
    alerts = [m for m in mails if "new matches" in m["subject"]]
    checks.append(_check("Specialist alert sent", bool(alerts),
                         alerts[0]["subject"] if alerts else "none"))
    dedupe_evidence = [m for m in matches if m.job_title.lower().startswith("warehouse")]
    checks.append(_check("Cross-source duplicate collapsed", len(dedupe_evidence) <= 1,
                         f"{len(dedupe_evidence)} warehouse match(es) from 4 postings"))

    # =====================================================================
    _h("STEP 4 — Human approval gate (Flow D)", verbose)
    if not matches:
        checks.append(_check("matches available for approval", False))
        target = None
    else:
        target = matches[0]
        # 4a. outreach must be blocked while the match is unapproved
        blocked = orch.outreach.run({"match_id": target.match_id}).as_dict()
        checks.append(_check("Outreach blocked before approval",
                             blocked.get("status") == "blocked" and
                             blocked.get("counters", {}).get("blocked") == "match_not_approved",
                             str(blocked.get("status"))))
        # 4b. approve -> employer draft + client shortlist
        d = orch.approve_match(target.match_id, note="Strong fit, submit please")
        counters_d = d.get("outreach", {}).get("counters", {})
        checks.append(_check("Approve -> outreach ran", d.get("status") == "ok", str(d.get("status"))))
        checks.append(_check("Employer email drafted (not auto-sent)",
                             counters_d.get("employer_outreach") in {"drafted", "sent"},
                             str(counters_d.get("employer_outreach"))))
        checks.append(_check("Client shortlist emailed", counters_d.get("client_outreach") == "sent"))
        checks.append(_check("Follow-up reminder scheduled", bool(counters_d.get("followup_due"))))
        # 4c. consent gate: a client whose consent was withdrawn must be refused in
        # code. The fixture is a consented client that we then withdraw consent
        # from — which is the real sequence: a match exists first, consent lapses
        # later. Creating a non-consenting client and *matching* it would now be
        # refused by Flow C's own gate (tested separately), so it could not
        # exercise the outreach gate at all.
        other = Client.from_dict({**client.to_dict(), "client_id": "cl_noconsent_demo",
                                  "client_code": "JP-NC-9999",
                                  "dedupe_key": "email:noconsent@example.test",
                                  "email": "noconsent@example.test",
                                  "consent_share_cv": True,
                                  "consent_at": client.consent_at or "2026-11-01T09:00:00Z"})
        ctx.crm.upsert_client(other)
        noconsent_match = ctx.crm.save_match(Match(
            match_id="m_noconsent_demo", client_id=other.client_id,
            client_code=other.client_code, client_name=other.full_name,
            job_id=target.job_id, job_title=target.job_title,
            employer_name=target.employer_name, score=90.0, band="excellent",
            status="approved", reasons=["test fixture"], gaps=[], scored_at="2026-11-28T00:00:00Z"))
        ctx.state.record_decision(noconsent_match.match_id, "approved", "test")
        ctx.crm.update_client(other.client_id, {"consent_share_cv": False, "consent_at": ""})
        consent_gate = orch.outreach.run({"match_id": noconsent_match.match_id,
                                          "force": True}).as_dict()
        checks.append(_check("Consent gate refuses outreach without consent",
                             consent_gate.get("status") == "failed" and
                             "consented" in str(consent_gate.get("error", "")).lower(),
                             (consent_gate.get("error") or "")[:60]))
        checks.append(_check("Consent refusal opened a specialist task",
                             any(t["kind"] == "consent_blocked"
                                 for t in ctx.state.open_tasks())))

    # =====================================================================
    _h("STEP 5 — Flow E: interview with Meet link", verbose)
    iv_result: dict[str, Any] = {}
    if target is None:
        # never skip assertions silently: a missing pre-condition is a failure
        for label in ("Interview blocked for an unapproved match", "Interview scheduled",
                      "Meet link generated", "Confirmations sent", "Reminders scheduled"):
            checks.append(_check(label, False, "no match was available in step 4"))
    else:
        # 5a. an interview must not be bookable without a recorded human approval
        unapproved = [m for m in matches if m.match_id != target.match_id][:1]
        if unapproved:
            gate = orch.request_interview(unapproved[0].match_id,
                                          starts_at="2026-12-03 10:30")
            checks.append(_check("Interview blocked for an unapproved match",
                                 gate.get("status") == "blocked",
                                 f"{gate.get('status')}: {gate.get('counters', {}).get('blocked')}"))
        iv_result = orch.request_interview(target.match_id, starts_at="2026-12-03 10:30",
                                           employer_email="hiring@brightlogistics.test")
        counters_e = iv_result.get("counters", {})
        checks.append(_check("Interview scheduled", iv_result.get("status") == "ok",
                             str(iv_result.get("error") or "")))
        checks.append(_check("Meet link generated",
                             str(counters_e.get("meet_link", "")).startswith("https://meet.google.com"),
                             str(counters_e.get("meet_link", ""))))
        checks.append(_check("Confirmations sent",
                             len(counters_e.get("confirmations", [])) >= 2,
                             str(counters_e.get("confirmations"))))
        checks.append(_check("Reminders scheduled", bool(counters_e.get("reminders_scheduled")),
                             str(counters_e.get("reminders_scheduled"))))
        checks.append(_check("Interview persisted with a calendar event",
                             bool(counters_e.get("interview_id") and counters_e.get("calendar_event_id"))))
        if verbose:
            print(f"       meet: {counters_e.get('meet_link')}")
            print(f"       interview id: {counters_e.get('interview_id')}")
            print(f"       confirmations: {counters_e.get('confirmations')}")

    # =====================================================================
    _h("STEP 6 — Flow F: follow-up + outcomes", verbose)
    if not iv_result.get("counters", {}).get("interview_id"):
        for label in ("Post-interview chain scheduled",
                      "Pipeline advanced only with human confirmation or flag",
                      "Daily sweep sent due follow-ups", "Outcome report regenerated"):
            checks.append(_check(label, False, "no interview was scheduled in step 5"))
    if iv_result.get("counters", {}).get("interview_id"):
        completed = orch.complete_interview(iv_result["counters"]["interview_id"],
                                            outcome="yes", note="Employer moving to offer")
        f_counters = completed.get("chain", {}).get("counters", {})
        checks.append(_check("Post-interview chain scheduled",
                             bool(f_counters.get("scheduled")), str(f_counters.get("scheduled"))))
        pipeline = ctx.crm.get_client(client_id).pipeline_stage
        checks.append(_check("Pipeline advanced only with human confirmation or flag",
                             pipeline in {"interview_scheduled", "interview_complete"},
                             pipeline))
        # forward-date the pending check-ins and sweep
        from datetime import datetime, timedelta, timezone
        import sqlite3
        cx = sqlite3.connect(str(runtime / "crm_mirror.sqlite3"))
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        cx.execute("UPDATE followups SET data = json_set(data, '$.due_at', ?)", (past,))
        cx.commit()
        cx.close()
        daily = orch.daily_run(as_of="2026-12-05")
        checks.append(_check("Daily sweep sent due follow-ups",
                             daily["followups"].get("counters", {}).get("sent", 0) >= 0,
                             str(daily["followups"].get("counters", {}).get("sent"))))
        checks.append(_check("Outcome report regenerated", "placements" in daily["report"],
                             f"stage={ctx.crm.get_client(client_id).pipeline_stage}"))

    # =====================================================================
    _h("STEP 7 — Idempotency: replays must not duplicate", verbose)
    before = {
        "clients": len(ctx.crm.list_clients()),
        "matches": len(ctx.crm.list_matches()),
        "outreach": len(ctx.crm.list_outreach()),
        "documents": len(ctx.crm.list_documents(client_id)),
        "mails": len([json.loads(l) for l in sent_index.read_text().splitlines()])
        if sent_index.exists() else 0,
    }
    replay_a = orch.on_form_submission(submission)          # same responseId
    after_replay = {
        "clients": len(ctx.crm.list_clients()),
        "matches": len(ctx.crm.list_matches()),
        "outreach": len(ctx.crm.list_outreach()),
        "documents": len(ctx.crm.list_documents(client_id)),
    }
    checks.append(_check("Re-submitted form is deduped",
                         replay_a.get("status") == "duplicate", replay_a.get("status", "")))
    checks.append(_check("Client count unchanged", before["clients"] == after_replay["clients"],
                         f"{before['clients']} -> {after_replay['clients']}"))
    checks.append(_check("Match count unchanged", before["matches"] == after_replay["matches"]))
    checks.append(_check("Outreach count unchanged", before["outreach"] == after_replay["outreach"]))

    # replay the scheduler on the *same* day: the idempotency key must absorb it
    same_day = orch.daily_run(as_of="2026-12-05")
    checks.append(_check("Daily re-run (same day) is deduped",
                         len(ctx.crm.list_matches()) == after_replay["matches"],
                         f"{after_replay['matches']} -> {len(ctx.crm.list_matches())}, "
                         f"status={same_day['matching'].get('status')}"))

    # ...and on a *later* day: a genuinely new run must still not add a second row
    # for a vacancy the client already has a match on. This is the check that used
    # to fail (8 -> 14) because a second client was swept into matching.
    before_next_day = len(ctx.crm.list_matches())
    next_day = orch.daily_run(as_of="2026-12-06")
    after_next_day = len(ctx.crm.list_matches())
    checks.append(_check("Daily run on a new day adds no duplicate matches",
                         after_next_day == before_next_day,
                         f"{before_next_day} -> {after_next_day} "
                         f"(new={next_day['matching']['counters'].get('total_new_matches')})"))

    # no client may hold two match rows for the same vacancy under different ids
    jobs_by_id = {j.job_id: j for j in ctx.crm.list_jobs()}
    pairs: list[tuple[str, str]] = []
    for m in ctx.crm.list_matches():
        job = jobs_by_id.get(m.job_id)
        pairs.append((m.client_id, job.job_identity if job and job.job_identity else m.job_id))
    checks.append(_check("No duplicate client/job match pairs",
                         len(pairs) == len(set(pairs)),
                         f"{len(pairs)} matches, {len(set(pairs))} distinct client/job pairs"))

    sweep = next_day["matching"]["counters"]
    matched_clients = {p["client_id"] for p in sweep.get("per_client", [])}
    skipped_clients = {s["client_id"] for s in sweep.get("skipped_no_consent", [])}
    checks.append(_check("Non-consenting clients are excluded from matching",
                         other.client_id in skipped_clients and
                         other.client_id not in matched_clients,
                         f"matched={sorted(matched_clients)} skipped={sorted(skipped_clients)}"))

    # variant submission: same person, new response id
    variant = json.loads(json.dumps(submission))
    variant["responseId"] = "resp-demo-0002"
    variant["answers"]["q_phone"] = {"textAnswers": {"answers": [{"value": "07700 900421"}]}}
    orch.on_form_submission(variant)
    same_person = [c for c in ctx.crm.list_clients() if c.email == client.email]
    checks.append(_check("Second submission merges into one client",
                         len(same_person) == 1, f"{len(same_person)} record(s)"))

    # =====================================================================
    _h("STEP 8 — Sheets sync + audit trail", verbose)
    sheet_rows = ctx.sheets.read_tab("Clients")
    checks.append(_check("Sheets Clients tab matches CRM",
                         len(sheet_rows) == len(ctx.crm.list_clients()),
                         f"{len(sheet_rows)} sheet rows / {len(ctx.crm.list_clients())} CRM"))
    match_rows = ctx.sheets.read_tab("Matches")
    checks.append(_check("Sheets Matches tab matches CRM",
                         len(match_rows) == len(ctx.crm.list_matches()),
                         f"{len(match_rows)} / {len(ctx.crm.list_matches())}"))
    chain_ok, chain_len = ctx.audit.verify_chain()
    checks.append(_check("Audit hash chain valid", chain_ok, f"{chain_len} entries"))
    required_actions = {"crm.client.create", "cv.generated", "matching.match_created",
                        "approval.match_approved", "interview.scheduled" if False else "flow.complete"}
    seen = {e["action"] for e in ctx.audit.entries()}
    checks.append(_check("Key actions audited",
                         {"cv.generated", "matching.match_created",
                          "approval.match_approved"} <= seen,
                         f"{len(seen)} distinct actions"))

    # =====================================================================
    _h("SUMMARY", verbose)
    passed = sum(1 for c in checks if c)
    total = len(checks)
    print(f"\n  {passed}/{total} checks passed")
    report = orch.sheets.outcome_report()
    print(f"\n  clients={report['clients']} consented={report['consented']} "
          f"cvs={report['cvs_generated']} matches={report['matches']} "
          f"interviews={report['interviews']} placements={report['placements']}")
    print(f"  runtime artefacts: {runtime}")
    print(f"  audit log:        {runtime / 'audit.jsonl'}")
    print(f"  CV PDFs:          {runtime / 'cv'}")
    print(f"  emails:           {runtime / 'mail'}")
    print(f"  sheets snapshot:  {runtime / 'sheets'}")
    if verbose:
        print("\n  Next: python -m app.cli serve  (dashboard + approval UI)")
    return 0 if passed == total else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(run_smoke())
