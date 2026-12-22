async function loadDashboard() {
  const q = new URLSearchParams(window.location.search);
  const url = '/api/dashboard/charts?days=' + (q.get('days') || 7) + (q.get('source') ? '&source=' + q.get('source') : '');
  try {
    const d = await api(url);
    document.getElementById('rangeLabel').textContent = d.range.start.slice(0, 10) + ' → ' + d.range.end.slice(0, 10) + ' · source: ' + d.source_filter;
    doughnut('statusChart', d.status, STATUS_COLORS);
    doughnut('alertChart', d.alerts_by_severity, SEV_COLORS);
    lineChart('tempChart', d.climate.labels, climateSeries(d.climate.rooms, 'temperature'), '°C');
    lineChart('humChart', d.climate.labels, climateSeries(d.climate.rooms, 'humidity'), '% RH');
  } catch (e) { document.getElementById('rangeLabel').textContent = 'Could not load charts: ' + e.message; }
}
document.addEventListener('DOMContentLoaded', loadDashboard);
setInterval(loadDashboard, 30000);
