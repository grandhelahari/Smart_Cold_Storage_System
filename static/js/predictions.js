// Prediction pages: animate risk bars from the server-provided data-risk values.
document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('[data-risk]').forEach(el => {
  const v = Math.max(0, Math.min(100, parseFloat(el.dataset.risk) || 0));
  el.style.width = v + '%'; el.style.background = v >= 66 ? 'var(--spoiled)' : v >= 33 ? 'var(--risk)' : 'var(--fresh)';
}));
