"""Server-rendered HTML for the specialist console.

No frameworks, no CDN, no build step — the whole UI is one inline stylesheet and
a few lines of vanilla JS. It must work behind the preview proxy and offline.
"""
from __future__ import annotations

import html
import json
from typing import Any

from app.core.models import Client

CSS = """
:root{
  --ink:#0f1d2b; --ink-2:#3d4d5c; --muted:#6b7c8c; --line:#dbe3ea; --bg:#f5f7f9;
  --card:#ffffff; --accent:#1f6f52; --accent-2:#10243d; --warn:#a8590b; --bad:#a52a2a;
  --ok:#1f6f52; --chip:#eef2f6;
  --mono: ui-monospace,SFMono-Regular,Menlo,monospace;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
header{background:var(--accent-2);color:#fff;padding:16px 24px;display:flex;
  align-items:center;gap:16px;flex-wrap:wrap}
header h1{font-size:16px;margin:0;font-weight:650;letter-spacing:.2px}
header .sub{font-size:12px;opacity:.72}
header .spacer{flex:1}
.badge{font-size:11px;padding:3px 8px;border-radius:11px;background:#ffffff22;
  border:1px solid #ffffff3d;letter-spacing:.3px}
main{padding:20px 24px 60px;max-width:1340px;margin:0 auto}
.grid{display:grid;gap:14px}
.kpis{grid-template-columns:repeat(auto-fit,minmax(132px,1fr));margin-bottom:16px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.kpi .v{font-size:22px;font-weight:660;line-height:1.1}
.kpi .l{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.6px;margin-top:3px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;margin-bottom:16px;
  overflow:hidden}
.card>h2{font-size:12px;margin:0;padding:11px 16px;border-bottom:1px solid var(--line);
  text-transform:uppercase;letter-spacing:.7px;color:var(--ink-2);background:#fbfcfd}
.card>h2 .n{color:var(--muted);font-weight:400;letter-spacing:0;text-transform:none}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:8px 12px;border-bottom:1px solid #eef2f5;vertical-align:top}
th{font-size:11px;text-transform:uppercase;letter-spacing:.5px;color:var(--muted);
  background:#fbfcfd;font-weight:600}
tr:last-child td{border-bottom:none}
tr:hover td{background:#fafcfd}
.num{font-variant-numeric:tabular-nums;font-weight:600}
.pill{display:inline-block;font-size:11px;padding:2px 8px;border-radius:10px;
  background:var(--chip);color:var(--ink-2);white-space:nowrap}
.pill.ok{background:#e7f3ed;color:var(--ok)} .pill.warn{background:#fdf1e2;color:var(--warn)}
.pill.bad{background:#fceaea;color:var(--bad)} .pill.info{background:#e9f0f8;color:#24527f}
.score{font-weight:700;font-variant-numeric:tabular-nums}
.bar{height:5px;border-radius:3px;background:#e6ebf0;overflow:hidden;min-width:64px;margin-top:4px}
.bar>i{display:block;height:100%;background:var(--accent)}
.reasons{margin:2px 0 0;padding-left:15px;color:var(--ink-2);font-size:12px}
.reasons li{margin:1px 0}
.gaps{color:var(--bad);font-size:12px}
.btn{font:inherit;font-size:12.5px;padding:5px 11px;border-radius:7px;border:1px solid var(--line);
  background:#fff;cursor:pointer;color:var(--ink)}
.btn:hover{border-color:#b9c7d3;background:#fafcfd}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.primary:hover{background:#1a5c44}
.btn.ghost{background:transparent}
.btn.danger{color:var(--bad);border-color:#e6c6c6}
.mono{font-family:var(--mono);font-size:11.5px}
.empty{padding:26px 16px;color:var(--muted);font-size:13px;text-align:center}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.tabs{display:flex;gap:6px;margin-bottom:14px;flex-wrap:wrap}
.tab{padding:6px 13px;border-radius:8px;border:1px solid var(--line);background:#fff;
  cursor:pointer;font-size:13px;color:var(--ink-2)}
.tab.on{background:var(--accent-2);color:#fff;border-color:var(--accent-2)}
.hide{display:none}
.toast{position:fixed;right:18px;bottom:18px;background:var(--ink);color:#fff;padding:11px 15px;
  border-radius:9px;font-size:13px;opacity:0;transition:opacity .2s;max-width:420px;z-index:99}
.toast.show{opacity:1}
a{color:#1a5c8a}
.small{font-size:12px;color:var(--muted)}
.cert{background:#fff4e0;color:#8a5300;border:1px solid #f0d9b0}
"""

JS = """
async function api(path, body){
  const r = await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body||{})});
  const j = await r.json().catch(()=>({error:'bad response'}));
  toast(j.error ? ('✕ '+j.error) : ('✓ '+ (j.status||'done')));
  if(!j.error) setTimeout(()=>location.reload(), 700);
  return j;
}
function toast(msg){
  const t=document.getElementById('toast'); t.textContent=msg; t.classList.add('show');
  clearTimeout(window.__t); window.__t=setTimeout(()=>t.classList.remove('show'),4200);
}
function approve(id){api('/api/matches/'+id+'/approve',{note:'approved from console'});}
function decline(id){api('/api/matches/'+id+'/decline',{note:'declined from console'});}
function schedule(id){const at=prompt('Interview date/time (YYYY-MM-DD HH:MM)','');if(at)api('/api/interviews',{match_id:id,starts_at:at});}
function tab(name){
  document.querySelectorAll('[data-tab]').forEach(e=>e.classList.toggle('on',e.dataset.tab===name));
  document.querySelectorAll('[data-panel]').forEach(e=>e.classList.toggle('hide',e.dataset.panel!==name));
}
"""


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def _pill(text: str, kind: str = "") -> str:
    return f'<span class="pill {kind}">{esc(text)}</span>'


def _score_cell(score: float) -> str:
    pct = max(0, min(100, float(score)))
    return (f'<div class="score">{score:.0f}</div>'
            f'<div class="bar"><i style="width:{pct:.0f}%"></i></div>')


def dashboard_html(state: dict[str, Any]) -> str:
    report = state.get("report", {})
    counters = state.get("counters", {})
    chain_ok, chain_len = state.get("audit_chain_ok", (False, 0))

    def kpi(value: Any, label: str) -> str:
        return f'<div class="kpi"><div class="v">{esc(value)}</div><div class="l">{esc(label)}</div></div>'

    kpis = "".join([
        kpi(report.get("clients", 0), "Clients"),
        kpi(report.get("cvs_generated", 0), "CVs generated"),
        kpi(report.get("matches", 0), "Matches scored"),
        kpi(report.get("matches_1_cert_away", 0), "1 cert away"),
        kpi(report.get("interviews", 0), "Interviews"),
        kpi(report.get("placements", 0), "Placements"),
        kpi(report.get("followups_pending", 0), "Follow-ups due"),
        kpi(counters.get("dead_letters_open", 0), "Dead letters"),
    ])

    # ---- matches ---------------------------------------------------------
    match_rows = []
    for m in state.get("matches", []):
        status_kind = {"recommended": "warn", "approved": "info",
                       "shared": "ok", "declined": "bad"}.get(m["status"], "")
        cert = ' <span class="pill cert">1 cert away</span>' if m.get("cert_away") else ""
        reasons = "".join(f"<li>{esc(r.split(': ', 1)[-1])}</li>" for r in m.get("reasons", [])[:3])
        gaps = "".join(f"<li>{esc(g.split(': ', 1)[-1])}</li>" for g in m.get("gaps", [])[:3])
        actions = ""
        if m["status"] == "recommended":
            actions = (f'<div class="row"><button class="btn primary" onclick="approve(\'{esc(m["match_id"])}\')">Approve</button>'
                       f'<button class="btn danger" onclick="decline(\'{esc(m["match_id"])}\')">Decline</button></div>')
        elif m["status"] in {"approved", "shared"}:
            actions = f'<button class="btn" onclick="schedule(\'{esc(m["match_id"])}\')">Book interview</button>'
        match_rows.append(f"""
        <tr>
          <td>{_score_cell(m["score"])}</td>
          <td><strong>{esc(m["job_title"])}</strong>{cert}
              <div class="small">{esc(m["employer_name"])} · {esc(m["location"])}</div></td>
          <td>{esc(m["client_name"])}<div class="small mono">{esc(m["client_code"])}</div></td>
          <td><ul class="reasons">{reasons}</ul>
              {f'<ul class="reasons gaps">{gaps}</ul>' if gaps else ''}</td>
          <td>{_pill(m["status"], status_kind)}</td>
          <td>{actions}</td>
        </tr>""")

    # ---- clients ---------------------------------------------------------
    client_rows = []
    for c in state.get("clients", []):
        consent = _pill("consented", "ok") if c["consent"] else _pill("no consent", "bad")
        client_rows.append(f"""
        <tr>
          <td class="mono">{esc(c["client_code"])}</td>
          <td><strong>{esc(c["full_name"])}</strong>
              <div class="small">{esc(c["email"])}</div></td>
          <td>{esc(c["location"])}<div class="small">{esc(c["availability"])}</div></td>
          <td>{_pill(c["stage"], "info")}</td>
          <td>{consent}</td>
          <td class="num">{esc(c["match_count"])}</td>
          <td class="num">{esc(f'{c["top_match"]:.0f}') if c["top_match"] else "—"}</td>
          <td><a class="btn" href="/approvals/{esc(c['client_id'])}">Review</a></td>
        </tr>""")

    # ---- tasks / runs / dlq ---------------------------------------------
    task_rows = "".join(
        f'<tr><td>{_pill(t.get("priority","normal"), "warn" if t.get("priority")=="high" else "")}</td>'
        f'<td>{esc(t.get("kind"))}</td><td>{esc(t.get("title"))}'
        f'<div class="small">{esc((t.get("detail") or "")[:180])}</div></td></tr>'
        for t in state.get("tasks", [])[:14]) or '<tr><td class="empty" colspan="3">No open tasks</td></tr>'

    run_rows = "".join(
        f'<tr><td class="mono">{esc(r["id"][-8:])}</td><td>{esc(r["flow"])}</td>'
        f'<td>{_pill(r["status"], "ok" if r["status"]=="ok" else "bad")}</td>'
        f'<td class="small mono">{esc((r.get("started_at") or "")[11:19])}</td>'
        f'<td class="small">{esc(json.dumps(r.get("counters", {}))[:110])}</td></tr>'
        for r in state.get("runs", [])[:12]) or '<tr><td class="empty" colspan="5">No runs yet</td></tr>'

    dlq_rows = "".join(
        f'<tr><td class="mono">{esc(d["flow"])}</td>'
        f'<td class="small">{esc((d.get("last_error") or "")[:120])}</td>'
        f'<td class="num">{esc(d["attempts"])}</td></tr>'
        for d in state.get("dead_letters", [])[:8]) or \
        '<tr><td class="empty" colspan="3">Queue empty — nothing parked</td></tr>'

    stages = "".join(
        f'<tr><td>{esc(k)}</td><td class="num">{esc(v)}</td></tr>'
        for k, v in (report.get("stages") or {}).items())

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Job Placement Assistant</title><style>{CSS}</style></head>
<body>
<header>
  <h1>Job Placement Assistant</h1>
  <span class="sub">specialist console · {esc(state.get("mode","demo"))} mode</span>
  <span class="spacer"></span>
  <span class="badge">audit chain {'OK' if chain_ok else 'BROKEN'} · {chain_len} entries</span>
  <span class="badge">{esc(len(state.get("clients", [])))} clients</span>
  <button class="btn ghost" style="color:#fff;border-color:#ffffff55"
     onclick="api('/api/daily',{{}})">Run daily sweep</button>
  <button class="btn ghost" style="color:#fff;border-color:#ffffff55"
     onclick="api('/api/dlq/replay',{{}})">Replay queue</button>
</header>
<main>
  <div class="grid kpis">{kpis}</div>

  <div class="tabs">
    <div class="tab on" data-tab="matches" onclick="tab('matches')">Matches ({len(state.get("matches", []))})</div>
    <div class="tab" data-tab="clients" onclick="tab('clients')">Caseload ({len(state.get("clients", []))})</div>
    <div class="tab" data-tab="ops" onclick="tab('ops')">Ops &amp; audit</div>
  </div>

  <div data-panel="matches">
    <div class="card"><h2>Ranked matches <span class="n">— agent recommends, you decide</span></h2>
      <table><thead><tr><th>Score</th><th>Role</th><th>Client</th><th>Why / gaps</th>
      <th>Status</th><th>Action</th></tr></thead>
      <tbody>{''.join(match_rows) or '<tr><td class="empty" colspan="6">No matches yet — submit an intake form</td></tr>'}</tbody></table>
    </div>
  </div>

  <div data-panel="clients" class="hide">
    <div class="card"><h2>Caseload</h2>
      <table><thead><tr><th>Code</th><th>Client</th><th>Location</th><th>Stage</th>
      <th>Consent</th><th>Matches</th><th>Top</th><th></th></tr></thead>
      <tbody>{''.join(client_rows) or '<tr><td class="empty" colspan="8">No clients yet</td></tr>'}</tbody></table>
    </div>
    <div class="grid" style="grid-template-columns:1fr 1fr">
      <div class="card"><h2>Pipeline stages</h2>
        <table><tbody>{stages or '<tr><td class="empty">No data</td></tr>'}</tbody></table></div>
      <div class="card"><h2>Weekly numbers</h2>
        <table><tbody>
          <tr><td>Clients consented</td><td class="num">{esc(report.get("consented",0))}</td></tr>
          <tr><td>CVs generated</td><td class="num">{esc(report.get("cvs_generated",0))}</td></tr>
          <tr><td>Matches approved</td><td class="num">{esc(report.get("approved_matches",0))}</td></tr>
          <tr><td>Average top score</td><td class="num">{esc(report.get("avg_top_score",0))}</td></tr>
          <tr><td>Interviews booked</td><td class="num">{esc(report.get("interviews",0))}</td></tr>
        </tbody></table></div>
    </div>
  </div>

  <div data-panel="ops" class="hide">
    <div class="card"><h2>Specialist task queue</h2>
      <table><thead><tr><th>Priority</th><th>Kind</th><th>Task</th></tr></thead>
      <tbody>{task_rows}</tbody></table></div>
    <div class="card"><h2>Recent flow runs</h2>
      <table><thead><tr><th>Run</th><th>Flow</th><th>Status</th><th>Started</th><th>Counters</th></tr></thead>
      <tbody>{run_rows}</tbody></table></div>
    <div class="card"><h2>Dead-letter queue <span class="n">— nothing is dropped</span></h2>
      <table><thead><tr><th>Flow</th><th>Last error</th><th>Attempts</th></tr></thead>
      <tbody>{dlq_rows}</tbody></table></div>
  </div>
</main>
<div class="toast" id="toast"></div>
<script>{JS}</script>
</body></html>"""


def approvals_html(client: Client, matches: list[dict[str, Any]]) -> str:
    rows = []
    for m in matches:
        cert = ' <span class="pill cert">1 cert away</span>' if m.get("cert_away") else ""
        reasons = "".join(f"<li>{esc(r.split(': ', 1)[-1])}</li>" for r in m.get("reasons", []))
        gaps = "".join(f"<li>{esc(g.split(': ', 1)[-1])}</li>" for g in m.get("gaps", []))
        rows.append(f"""
        <div class="card">
          <h2>{esc(m["job_title"])} <span class="n">— {esc(m["employer_name"])} · {esc(m["band"])}</span></h2>
          <div style="padding:14px 16px">
            <div class="row" style="justify-content:space-between">
              <div>{_score_cell(m["score"])}</div>
              <div class="row">
                <button class="btn primary" onclick="approve('{esc(m['match_id'])}')">Approve &amp; send to employer</button>
                <button class="btn danger" onclick="decline('{esc(m['match_id'])}')">Decline</button>
                <button class="btn" onclick="schedule('{esc(m['match_id'])}')">Book interview</button>
              </div>
            </div>
            {cert}
            <p class="small" style="margin:10px 0 2px">Why this matches</p>
            <ul class="reasons">{reasons}</ul>
            <p class="small" style="margin:10px 0 2px">Gaps to discuss</p>
            <ul class="reasons gaps">{gaps}</ul>
          </div>
        </div>""")
    consent_notice = (
        '<div class="card"><h2>Consent</h2><div style="padding:14px 16px">'
        f'{"✓ Consent on file — employer outreach permitted." if client.consent_share_cv else "✕ No consent on file. Outreach to employers is blocked by the consent gate."}'
        "</div></div>")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Review {esc(client.full_name)}</title><style>{CSS}</style></head>
<body>
<header><h1>{esc(client.full_name)} <span class="sub">({esc(client.client_code)})</span></h1>
  <span class="spacer"></span><a class="btn ghost" style="color:#fff;border-color:#ffffff55" href="/">← Console</a>
</header>
<main>
  {consent_notice}
  <div class="card"><h2>Client profile</h2><div style="padding:14px 16px" class="small">
    {esc(client.location)} · {esc(client.availability)} · {esc(", ".join(client.skills))}
    <br>Certifications: {esc(", ".join(client.certifications) or "none")}
    <br>Constraints: {esc(client.schedule_constraints or "none")} · Transport: {esc(", ".join(client.transport) or "unknown")}
    <br>Salary expectation: {esc(client.salary_expectation or "not given")} · Preferred: {esc(", ".join(client.preferred_job_types))}
  </div></div>
  {''.join(rows) or '<div class="card"><div class="empty">No matches awaiting approval.</div></div>'}
</main>
<div class="toast" id="toast"></div>
<script>{JS}</script></body></html>"""


def not_found_page(message: str) -> str:
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Not found</title>
<style>{CSS}</style></head><body><header><h1>Not found</h1></header>
<main><div class="card"><div class="empty">{esc(message)}</div></div>
<p><a href="/">← back to the console</a></p></main></body></html>"""
