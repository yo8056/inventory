// Shared helpers: auto-refresh a page when its server state changes (draft pages while AI works).
(function () {
  const el = document.querySelector('[data-watch]');
  if (!el) return;
  const url = el.dataset.watch;
  let base = null;
  async function tick() {
    try {
      const r = await fetch(url, { cache: 'no-store' });
      const s = await r.json();
      const key = JSON.stringify(s);
      if (base === null) base = key;
      else if (key !== base) { location.reload(); return; }
      document.querySelectorAll('.js-busy').forEach(b => b.hidden = !s.busy);
    } catch (e) { /* server restarting */ }
    setTimeout(tick, 1500);
  }
  tick();
})();

// Auto-refresh list pages every few seconds (drafts, notifications) unless the user is typing.
(function () {
  const el = document.querySelector('[data-autorefresh]');
  if (!el) return;
  setInterval(() => {
    const a = document.activeElement;
    if (a && ['INPUT', 'SELECT', 'TEXTAREA'].includes(a.tagName)) return;
    location.reload();
  }, parseInt(el.dataset.autorefresh, 10) || 4000);
})();
