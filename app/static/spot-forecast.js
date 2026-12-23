/* Forecast snapshots are rendered from the same cached data as the first view. */
(() => {
  'use strict';
  const shell = document.querySelector('.spot-detail-shell');
  if (!shell) return;
  const conditions = shell.querySelector('.conditions-panel');
  const rows = [...shell.querySelectorAll('[data-outlook-hour]')];
  const range = shell.querySelector('[data-forecast-range]');
  let selectedHour = Number(range.value);

  document.addEventListener('forecast:change', event => {
    const {hour, snapshot} = event.detail;
    if (!snapshot?.conditions_html) return;
    if (hour !== selectedHour) {
      conditions.innerHTML = snapshot.conditions_html;
      selectedHour = hour;
    }
    // Each row covers three hours, so highlight the last one that has started.
    const current = rows.filter(row => Number(row.dataset.outlookHour) <= hour).pop();
    rows.forEach(row => {
      row.classList.toggle('is-selected', row === current);
      const link = row.querySelector('.outlook-time');
      if (row === current) link.setAttribute('aria-current', 'true');
      else link.removeAttribute('aria-current');
    });
    const backLink = shell.querySelector('.back-link');
    backLink.href = '/?h=' + hour;
  });

  rows.forEach(row => {
    row.addEventListener('click', event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey) return;
      event.preventDefault();
      range.value = row.dataset.outlookHour;
      range.dispatchEvent(new Event('input', {bubbles: true}));
      range.dispatchEvent(new Event('change', {bubbles: true}));
      // The details sit above the outlook, out of view on a phone.
      const calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      shell.querySelector('.forecast-time-control').scrollIntoView({behavior: calm ? 'auto' : 'smooth', block: 'start'});
    });
  });
})();
