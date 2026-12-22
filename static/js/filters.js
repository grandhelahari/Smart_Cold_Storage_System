// Auto-submit filter forms when a <select data-auto> changes.
document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('select[data-auto]').forEach(s =>
  s.addEventListener('change', () => s.form.submit())));
