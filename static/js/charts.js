// Chart.js helpers. Every chart is fed by a JSON endpoint backed by database queries.
const PALETTE = ['#0b6f7c', '#e8890c', '#6b4bd1', '#1f9d55', '#d63a3a', '#0b7fb3', '#a03a8a', '#8a6d00'];
const STATUS_COLORS = {'Fresh': '#1f9d55', 'At Risk': '#e8890c', 'Spoiled': '#d63a3a', 'Unknown': '#7b8a93'};
const SEV_COLORS = {'Low': '#4f9bd1', 'Medium': '#e8890c', 'High': '#d9531e', 'Critical': '#d63a3a'};
const _charts = {};
function drawChart(id, cfg, emptyMsg) {
  const el = document.getElementById(id); if (!el) return;
  if (_charts[id]) _charts[id].destroy();
  const box = el.parentElement; box.querySelectorAll('.empty').forEach(n => n.remove());
  const has = (cfg.data.datasets || []).some(d => (d.data || []).some(v => v !== null && v !== 0 && v !== undefined));
  el.style.display = has ? '' : 'none';
  if (!has) { const d = document.createElement('div'); d.className = 'empty'; d.textContent = emptyMsg || 'No data for the selected filters.'; box.appendChild(d); return; }
  cfg.options = Object.assign({responsive: true, maintainAspectRatio: false, interaction: {mode: 'index', intersect: false}}, cfg.options || {});
  _charts[id] = new Chart(el, cfg);
}
function lineChart(id, labels, series, yTitle, extra) {
  drawChart(id, {type: 'line', data: {labels, datasets: series.map((s, i) => ({label: s.label, data: s.data, borderColor: s.color || PALETTE[i % 8],
    backgroundColor: (s.color || PALETTE[i % 8]) + '22', tension: .25, pointRadius: labels.length > 60 ? 0 : 2, spanGaps: true, borderWidth: 2, borderDash: s.dash || []}))},
    options: Object.assign({scales: {y: {title: {display: !!yTitle, text: yTitle}}}}, extra || {})});
}
function barChart(id, labels, series, stacked) {
  drawChart(id, {type: 'bar', data: {labels, datasets: series.map((s, i) => ({label: s.label, data: s.data, backgroundColor: s.color || PALETTE[i % 8]}))},
    options: {scales: {x: {stacked: !!stacked}, y: {stacked: !!stacked, beginAtZero: true, ticks: {precision: 0}}}}});
}
function doughnut(id, obj, colors) {
  const labels = Object.keys(obj);
  drawChart(id, {type: 'doughnut', data: {labels, datasets: [{data: labels.map(k => obj[k]), backgroundColor: labels.map(k => colors[k] || '#7b8a93')}]},
    options: {plugins: {legend: {position: 'bottom'}}}});
}
const climateSeries = (rooms, key) => Object.entries(rooms).map(([name, v]) => ({label: name, data: v[key]}));
