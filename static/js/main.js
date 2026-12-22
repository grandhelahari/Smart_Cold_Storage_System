// Shared behaviour: sidebar toggle, confirm-before-destructive-action, CSRF helper, loading states
document.addEventListener('DOMContentLoaded', () => {
  const btn = document.getElementById('menuBtn'), side = document.getElementById('sidebar');
  if (btn && side) btn.addEventListener('click', () => side.classList.toggle('open'));
  document.querySelectorAll('form[data-confirm]').forEach(f => f.addEventListener('submit', e => {
    if (!confirm(f.dataset.confirm)) e.preventDefault();
  }));
  document.querySelectorAll('form').forEach(f => f.addEventListener('submit', e => {
    if (e.defaultPrevented) return;
    const b = f.querySelector('button[type=submit].js-busy');
    if (b) { b.disabled = true; b.dataset.t = b.innerHTML; b.innerHTML = '<span class="spinner-border spinner-border-sm"></span> Working…'; }
  }));
  document.querySelectorAll('[data-live-filter]').forEach(inp => inp.addEventListener('input', () => {
    const t = document.querySelector(inp.dataset.liveFilter), q = inp.value.toLowerCase();
    t.querySelectorAll('tbody tr').forEach(tr => tr.style.display = tr.textContent.toLowerCase().includes(q) ? '' : 'none');
  }));
});
const csrfToken = () => (document.querySelector('meta[name=csrf-token]') || {}).content || '';
async function api(url, opts = {}) {
  opts.headers = Object.assign({'X-CSRFToken': csrfToken(), 'Accept': 'application/json'}, opts.headers || {});
  const r = await fetch(url, opts);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
