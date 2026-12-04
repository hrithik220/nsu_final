"""The single-page operator console (self-contained HTML + vanilla JS).

Design goals:
  * Show the most operationally important information first.
  * Every number on screen comes from a real API call - nothing decorative.
  * Safe wording throughout: "suspected loss", "needs verification".
  * No automatic dispatch: assigning a case records a proposal for a named
    human owner only.
"""
from __future__ import annotations

OPERATOR_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NeuraFlow | Water Loss &amp; Leak Prioritization Command Platform</title>
<style>
  :root{
    --bg:#0e1420; --panel:#161f2e; --panel2:#1d2839; --line:#2b3away;
    --line:#2b3a52; --txt:#e8eef7; --muted:#8fa3bf; --accent:#3fa9f5;
    --high:#ff5d5d; --med:#ffb020; --low:#4ec9a0; --warn:#c77dff;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--txt);
       font:14px/1.5 "Segoe UI",system-ui,-apple-system,sans-serif}
  header{background:linear-gradient(90deg,#132033,#1a2740);border-bottom:1px solid var(--line);
         padding:14px 20px;display:flex;flex-wrap:wrap;gap:14px;align-items:center;
         position:sticky;top:0;z-index:20}
  h1{font-size:17px;margin:0;font-weight:600;letter-spacing:.3px}
  .sub{color:var(--muted);font-size:12px}
  .spacer{flex:1}
  button{background:var(--panel2);color:var(--txt);border:1px solid var(--line);
         border-radius:6px;padding:6px 12px;cursor:pointer;font-size:13px}
  button:hover{background:#27354b;border-color:var(--accent)}
  button.primary{background:#1b4f7a;border-color:#2b7fb8}
  button.warn{border-color:#6b4a1f;color:#ffcf7a}
  select,input{background:var(--panel2);color:var(--txt);border:1px solid var(--line);
               border-radius:6px;padding:6px 9px;font-size:13px}
  main{display:grid;grid-template-columns:minmax(560px,1.15fr) minmax(420px,1fr);
       gap:16px;padding:16px;align-items:start}
  @media(max-width:1100px){main{grid-template-columns:1fr}}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:10px;
        padding:14px;margin-bottom:16px}
  .card h2{font-size:14px;margin:0 0 10px;color:var(--accent);font-weight:600;
           text-transform:uppercase;letter-spacing:.6px}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th{text-align:left;color:var(--muted);font-weight:600;font-size:11px;
     text-transform:uppercase;letter-spacing:.5px;padding:6px 8px;
     border-bottom:1px solid var(--line)}
  td{padding:7px 8px;border-bottom:1px solid #222e42;vertical-align:top}
  tr.row{cursor:pointer}
  tr.row:hover td{background:#1b2739}
  tr.sel td{background:#1e3350}
  .badge{display:inline-block;padding:1px 7px;border-radius:10px;font-size:11px;
         font-weight:600;white-space:nowrap}
  .b-high{background:#5a1f1f;color:#ffb3b3;border:1px solid #8a3030}
  .b-med{background:#5a4318;color:#ffd699;border:1px solid #8a6828}
  .b-low{background:#17452f;color:#9ce8c6;border:1px solid #2a6b4a}
  .b-live{background:#17452f;color:#9ce8c6;border:1px solid #2a6b4a}
  .b-stale{background:#5a4318;color:#ffd699;border:1px solid #8a6828}
  .b-offline{background:#5a1f1f;color:#ffb3b3;border:1px solid #8a3030}
  .b-review{background:#3d2a5c;color:#d8b6ff;border:1px solid #5f4488}
  .b-ok{background:#17452f;color:#9ce8c6;border:1px solid #2a6b4a}
  .kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(112px,1fr));gap:10px}
  .kpi{background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:9px}
  .kpi .k{color:var(--muted);font-size:10.5px;text-transform:uppercase;letter-spacing:.5px}
  .kpi .v{font-size:20px;font-weight:700;margin-top:2px}
  .fact{display:flex;justify-content:space-between;gap:10px;padding:5px 0;
        border-bottom:1px solid #222e42;font-size:12.5px}
  .fact .n{color:var(--muted);flex-shrink:0}
  .fact .d{color:var(--muted);font-size:11.5px;text-align:right;flex:1}
  .fact .val{font-weight:600;min-width:52px;text-align:right}
  .bar{height:6px;background:#22304a;border-radius:3px;overflow:hidden;margin-top:3px}
  .bar i{display:block;height:100%;background:var(--accent)}
  ul.evidence{margin:6px 0 0;padding-left:17px;font-size:12.5px;color:#cfdcec}
  ul.evidence li{margin-bottom:4px}
  .agree{border-left:3px solid var(--low);padding-left:9px}
  .disagree{border-left:3px solid var(--high);padding-left:9px}
  .human{border-left:3px solid var(--warn);padding-left:9px}
  .note{font-size:11.5px;color:var(--muted);margin-top:8px}
  .audit{font-size:12px;max-height:290px;overflow:auto}
  .audit div{padding:4px 0;border-bottom:1px solid #222e42}
  .toast{position:fixed;right:18px;bottom:18px;background:#1e3350;border:1px solid var(--accent);
         border-radius:8px;padding:10px 14px;max-width:460px;display:none;z-index:50;font-size:13px}
  .scroll{overflow:auto}
  .mono{font-family:Consolas,monospace;font-size:11.5px}
  .tag{display:inline-block;background:#22304a;border:1px solid var(--line);
       border-radius:4px;padding:1px 6px;font-size:11px;margin:2px 3px 2px 0}
</style>
</head>
<body>
<header>
  <div>
    <h1>NeuraFlow &mdash; Water Loss Command Platform</h1>
    <div class="sub" id="hdr-sub">Loading&hellip;</div>
  </div>
  <div class="spacer"></div>
  <div>
    <span class="sub" style="margin-right:6px">Scenario</span>
    <select id="scenario-sel" onchange="replayScenario(this.value)">
      <option value="">live baseline</option>
      <option value="A">A - billing spike</option>
      <option value="B">B - report flood</option>
      <option value="C">C - stale pressure</option>
      <option value="D">D - combined stress</option>
      <option value="E">E - case closure</option>
    </select>
    <button onclick="replayScenario('B')">Replay B</button>
    <button onclick="replayScenario('C')">Replay C</button>
    <button class="warn" onclick="resetScenario()">Live baseline</button>
  </div>
</header>

<main>
  <section>
    <div class="card">
      <h2>Operational overview</h2>
      <div class="kpis" id="kpis"></div>
      <div class="note" id="queue-expl"></div>
    </div>

    <div class="card">
      <h2>Ranked investigation queue</h2>
      <div class="scroll">
      <table>
        <thead><tr>
          <th>Rank</th><th>DMA</th><th>Priority</th><th>Conf.</th>
          <th>Feed</th><th>Review</th><th>Recommended next step</th>
        </tr></thead>
        <tbody id="queue-body"></tbody>
      </table>
      </div>
      <div class="note">
        Wording is deliberately cautious: <b>suspected loss</b>, <b>needs verification</b>,
        <b>unusual pattern</b>. The platform never dispatches a crew automatically.
      </div>
    </div>

    <div class="card">
      <h2>Scenario replay status</h2>
      <div id="scen-status"></div>
    </div>
  </section>

  <section>
    <div class="card" id="detail-card">
      <h2>DMA evidence</h2>
      <div id="detail"><div class="note">Select a DMA from the queue.</div></div>
    </div>

    <div class="card">
      <h2>Case workflow</h2>
      <div id="case-panel"><div class="note">Select a DMA, then create a case.</div></div>
    </div>
  </section>
</main>

<div class="toast" id="toast"></div>

<script>
const S = { queue:[], selected:null, detail:null, caseId:null, scenario:null };

function toast(msg){
  const t=document.getElementById('toast');
  t.textContent=msg; t.style.display='block';
  clearTimeout(t._h); t._h=setTimeout(()=>t.style.display='none',4200);
}
function esc(s){
  return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
async function api(path, opts){
  const r = await fetch(path, opts||{});
  if(!r.ok){
    let d='HTTP '+r.status;
    try{ d=(await r.json()).detail||d; }catch(e){}
    throw new Error(d);
  }
  return r.json();
}
function prioBadge(p){
  const base=p.replace('_review','');
  const cls = base==='high'?'b-high':base==='medium'?'b-med':'b-low';
  return `<span class="badge ${cls}">${esc(p.replace('_',' '))}</span>`;
}
function feedBadge(f){
  const cls = f==='live'?'b-live':f==='stale'?'b-stale':f==='offline'?'b-offline':'b-stale';
  return `<span class="badge ${cls}">${esc(f||'unknown')}</span>`;
}

async function loadHealth(){
  const h = await api('/health');
  document.getElementById('hdr-sub').innerHTML =
    `v${esc(h.app_version)} &middot; model ${esc(h.model_version)} &middot; policy ${esc(h.policy_version)}`
    + ` &middot; status <b>${esc(h.status)}</b>`
    + (h.active_scenario ? ` &middot; active scenario <b>${esc(h.active_scenario)}</b>` : '')
    + ` &middot; ${esc(h.rejected_rows_logged)} rows rejected &amp; logged`;
}

async function loadQueue(){
  const q = await api('/api/queue');
  S.queue = q.queue;
  S.scenario = q.scenario;
  document.getElementById('scenario-sel').value = q.scenario||'';
  document.getElementById('queue-expl').innerHTML =
    '<b>Why #1 leads #2:</b> '+esc(q.explanation||'');

  const rev = S.queue.filter(x=>x.review_required).length;
  const deg = S.queue.filter(x=>x.freshness_status!=='live').length;
  const hi  = S.queue.filter(x=>x.priority.startsWith('high')).length;
  document.getElementById('kpis').innerHTML = `
    <div class="kpi"><div class="k">DMAs monitored</div><div class="v">${S.queue.length}</div></div>
    <div class="kpi"><div class="k">High priority</div><div class="v">${hi}</div></div>
    <div class="kpi"><div class="k">Needs review</div><div class="v">${rev}</div></div>
    <div class="kpi"><div class="k">Degraded feed</div><div class="v">${deg}</div></div>`;

  document.getElementById('queue-body').innerHTML = S.queue.map(x=>`
    <tr class="row ${S.selected===x.dma_id?'sel':''}" onclick="selectDma('${x.dma_id}')">
      <td><b>#${x.rank}</b></td>
      <td><div><b>${esc(x.dma_id)}</b></div><div class="sub" style="color:var(--muted);font-size:11px">${esc(x.name)}</div></td>
      <td>${prioBadge(x.priority)}</td>
      <td>${(x.confidence*100).toFixed(0)}%</td>
      <td>${feedBadge(x.freshness_status)}</td>
      <td>${x.review_required?'<span class="badge b-review">REVIEW</span>':'<span class="badge b-ok">ready</span>'}</td>
      <td style="max-width:330px">${esc(x.recommended_action)}</td>
    </tr>`).join('');
}

async function selectDma(id){
  S.selected=id;
  await loadQueue();
  const d = await api('/api/dma/'+id);
  S.detail=d;
  renderDetail(d);
  renderCase(d);
}

function bar(v){
  const p=Math.max(0,Math.min(1,Number(v)||0));
  return `<div class="bar"><i style="width:${(p*100).toFixed(1)}%"></i></div>`;
}
function renderDetail(d){
  const f = (d.factors||[]).map(x=>`
    <div class="fact">
      <div style="flex:1">
        <div><span class="n">${esc(x.name)}</span></div>
        <div class="d">${esc(x.detail||'')}</div>
        ${bar(x.value)}
      </div>
      <div class="val">${x.value==null?'&mdash;':(typeof x.value==='number'?x.value.toFixed(3):esc(x.value))}</div>
    </div>`).join('');

  const agree=(d.signal_agreement||[]).map(s=>`<li>${esc(s)}</li>`).join('')||'<li class="sub">none recorded</li>';
  const dis=(d.signal_disagreement||[]).map(s=>`<li>${esc(s)}</li>`).join('')||'<li class="sub">none recorded</li>';
  const alt=(d.alternatives||[]).map(s=>`<li>${esc(s)}</li>`).join('')||'<li class="sub">none recorded</li>';
  const hum=(d.human_decision_required||[]).map(s=>`<li>${esc(s)}</li>`).join('');

  const roles=Object.entries(d.roles||{}).map(([k,v])=>
    `<span class="tag">${esc(k.replace(/_/g,' '))}: strength ${Number(v.strength).toFixed(2)} / conf ${Number(v.confidence).toFixed(2)}</span>`).join('');

  const sensor=d.sensor_feed_status;
  const sensorTxt = sensor
    ? `<span class="tag">sensor ${esc(sensor.sensor_id)}: ${feedBadge(sensor.feed_status)} last live ${esc(sensor.last_live_at)}</span>`
    : '<span class="tag">no scenario feed-status overlay applied</span>';

  const sites=(d.critical_sites||[]).map(s=>`<span class="tag">${esc(s.name)} (${esc(s.site_type)})</span>`).join('')||'<span class="tag">none</span>';
  const wos=(d.work_orders||[]).map(w=>`<span class="tag">${esc(w.wo_id)} ${esc(w.type)} &middot; ${esc(w.status)} &middot; SLA ${w.sla_hours_remaining}h</span>`).join('')||'<span class="tag">none</span>';

  document.getElementById('detail').innerHTML = `
    <div class="kpis" style="margin-bottom:10px">
      <div class="kpi"><div class="k">Rank</div><div class="v">#${d.rank}</div></div>
      <div class="kpi"><div class="k">Priority</div><div class="v" style="font-size:14px">${prioBadge(d.priority)}</div></div>
      <div class="kpi"><div class="k">Confidence</div><div class="v">${(d.confidence*100).toFixed(0)}%</div></div>
      <div class="kpi"><div class="k">Feed</div><div class="v" style="font-size:14px">${feedBadge(d.freshness_status)}</div></div>
    </div>
    <div class="fact"><span class="n">Recommended next step</span><span class="val" style="max-width:70%;text-align:right">${esc(d.recommended_action)}</span></div>
    ${d.review_required?'<div class="fact"><span class="n">Human review</span><span class="val"><span class="badge b-review">REQUIRED</span></span></div>':''}
    <div class="note mono" style="margin:8px 0">${esc(d.rationale)}</div>

    <h2 style="margin-top:14px">Ranking factors</h2>${f}

    <h2 style="margin-top:14px">Signal agreement</h2>
    <ul class="evidence agree">${agree}</ul>
    <h2 style="margin-top:10px">Signal disagreement</h2>
    <ul class="evidence disagree">${dis}</ul>

    <h2 style="margin-top:14px">Alternatives considered</h2>
    <ul class="evidence">${alt}</ul>

    <h2 style="margin-top:14px">What humans must decide</h2>
    <ul class="evidence human">${hum}</ul>

    <h2 style="margin-top:14px">Stored evidence</h2>
    <div>${roles}</div>
    <div style="margin-top:6px">${sensorTxt}</div>
    <div style="margin-top:6px"><span class="n" style="color:var(--muted);font-size:11px">CRITICAL SITES</span><br>${sites}</div>
    <div style="margin-top:6px"><span class="n" style="color:var(--muted);font-size:11px">WORK ORDERS</span><br>${wos}</div>`;
}

function renderCase(d){
  const existing=(d.cases||[]);
  if(existing.length){
    S.caseId=existing[0].case_id;
    loadCase(S.caseId);
    return;
  }
  document.getElementById('case-panel').innerHTML=`
    <div class="note">No case exists for ${esc(d.dma_id)} yet. Creating a case records it for
    human ownership &mdash; nothing is dispatched automatically.</div>
    <div style="margin-top:9px">
      <input id="own-role" placeholder="owner role (e.g. crew_lead_night)" value="crew_lead_night" style="width:190px">
      <input id="own-name" placeholder="owner name" value="Control Room Operator" style="width:190px">
      <button class="primary" onclick="createCase('${d.dma_id}')">Create case</button>
    </div>`;
}

async function createCase(dmaId){
  try{
    const c = await api('/api/cases',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({dma_id:dmaId})});
    S.caseId=c.case_id;
    toast('Case '+c.case_id+' created (status: '+c.status+').');
    await selectDma(dmaId);
  }catch(e){ toast('Create failed: '+e.message); }
}

async function loadCase(id){
  const c = await api('/api/cases/'+id);
  const a=(c.audit||[]).map(x=>`<div><b>${esc(x.event)}</b> <span class="sub" style="color:var(--muted)">${esc(x.ts)} by ${esc(x.actor||'system')}</span>`
    + (x.from_status||x.to_status?` <span class="mono">[${esc(x.from_status||'-')} &rarr; ${esc(x.to_status||'-')}]</span>`:'')
    + `</div>`).join('')||'<div class="sub">no audit events</div>';
  const st=c.status;
  document.getElementById('case-panel').innerHTML=`
    <div class="fact"><span class="n">Case</span><span class="val mono">${esc(c.case_id)}</span></div>
    <div class="fact"><span class="n">DMA</span><span class="val">${esc(c.dma_id)}</span></div>
    <div class="fact"><span class="n">Priority</span><span class="val">${prioBadge(c.priority)}</span></div>
    <div class="fact"><span class="n">Confidence</span><span class="val">${(c.confidence*100).toFixed(0)}%</span></div>
    <div class="fact"><span class="n">Status</span><span class="val"><span class="badge ${st==='closed'?'b-low':'b-med'}">${esc(st)}</span></span></div>
    <div class="fact"><span class="n">Owner</span><span class="val">${esc(c.owner_role||'unassigned')} / ${esc(c.owner_name||'-')}</span></div>
    <div class="fact"><span class="n">Next step</span><span class="val" style="max-width:62%;text-align:right">${esc(c.recommended_action||'')}</span></div>
    <div style="margin-top:10px;display:flex;gap:7px;flex-wrap:wrap">
      <button class="primary" onclick="caseAct('${c.case_id}','assign')">Assign</button>
      <button onclick="caseAct('${c.case_id}','acknowledge')">Acknowledge</button>
      <button class="warn" onclick="caseAct('${c.case_id}','escalate')">Escalate</button>
      <button onclick="caseAct('${c.case_id}','close')">Close</button>
    </div>
    <div class="note">Assign records a proposal for a named human owner. The platform
    never dispatches a crew on its own.</div>
    <h2 style="margin-top:12px">Audit history</h2>
    <div class="audit">${a}</div>`;
}

async function caseAct(id, act){
  try{
    let url=`/api/cases/${id}/`, opts={method:'POST',headers:{'Content-Type':'application/json'}};
    if(act==='assign'){
      opts.body=JSON.stringify({owner_role:document.getElementById('own-role')?.value||'crew_lead_night',
                                owner_name:document.getElementById('own-name')?.value||'Control Room Operator'});
      url+='assign';
    } else if(act==='acknowledge'){
      opts.body=JSON.stringify({actor:'operator',note:'acknowledged from console'}); url+='acknowledge';
    } else if(act==='escalate'){
      opts.body=JSON.stringify({actor:'operator',reason:'escalated for supervisor review'}); url+='escalate';
    } else {
      opts.body=JSON.stringify({actor:'operator',resolution_code:'verified_no_leak',notes:'closed from console'}); url+='close';
    }
    const c = await api(url,opts);
    toast('Case '+c.case_id+' -> '+c.status);
    await loadCase(id);
    if(S.selected) await selectDma(S.selected);
  }catch(e){ toast('Action failed: '+e.message); }
}

async function replayScenario(s){
  if(!s) { await refresh(); return; }
  try{
    toast('Replaying scenario '+s+' on a fresh database...');
    const r = await api('/api/scenarios/'+s+'/replay',{method:'POST'});
    toast('Scenario '+s+' replayed. checks passed: '+r.passed);
    S.selected=null;
    await refresh();
  }catch(e){ toast('Replay failed: '+e.message); }
}

async function resetScenario(){
  try{
    await api('/api/scenarios/reset',{method:'POST'});
    toast('Returned to the live baseline.');
    S.selected=null;
    await refresh();
  }catch(e){ toast('Reset failed: '+e.message); }
}

async function loadScenarios(){
  const s = await api('/api/scenarios');
  document.getElementById('scen-status').innerHTML = s.available.map(x=>`
    <div class="fact">
      <span class="n"><b>${esc(x.id)}</b> &mdash; ${esc(x.title)}</span>
      <span class="val">${x.replayed
        ? (x.passed?'<span class="badge b-ok">checks passed</span>':'<span class="badge b-med">findings</span>')
        : '<span class="badge b-stale">not replayed</span>'}</span>
    </div>`).join('');
}

async function refresh(){
  await loadHealth();
  await loadQueue();
  await loadScenarios();
  if(S.selected) await selectDma(S.selected);
}
refresh().catch(e=>toast('Load failed: '+e.message));
setInterval(()=>{loadHealth().catch(()=>{});},20000);
</script>
</body>
</html>
"""
