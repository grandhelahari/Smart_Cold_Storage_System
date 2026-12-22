// Polls the real run status from the database every 2 s while a run is active.
let simTimer = null;
async function pollSim() {
  try {
    const d = await api('/api/simulator/status');
    const a = d.active, box = document.getElementById('simLive');
    if (!box) return;
    if (!a) { box.innerHTML = '<span class="text-muted">No active run.</span>'; if (simTimer && window.__hadActive) { window.location.reload(); } window.__hadActive = false; return; }
    window.__hadActive = true;
    const pct = Math.round(100 * a.ticks_done / Math.max(1, a.planned_ticks));
    box.innerHTML = `<div class="d-flex justify-content-between"><b>${a.name || a.uid}</b><span class="badge-s b-src src-simulated">SIMULATED</span></div>
      <div class="small text-muted">${a.scenario} · seed ${a.seed} · every ${a.interval}s · state: <b>${a.status}</b></div>
      <div class="metric-bar my-2"><span style="width:${pct}%;background:var(--brand-2)"></span></div>
      <div class="small">${a.ticks_done}/${a.planned_ticks} ticks · ${a.readings} readings · last reading: ${a.last_reading_at || '—'}</div>`;
  } catch (e) { /* transient */ }
}
document.addEventListener('DOMContentLoaded', () => { if (document.getElementById('simLive')) { pollSim(); simTimer = setInterval(pollSim, 2000); } });
