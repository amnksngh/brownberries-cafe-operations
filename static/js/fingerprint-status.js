(() => {
  const source = document.currentScript.dataset.source;
  const pending = document.querySelector('[data-pending-uid]');
  const labels = document.querySelectorAll('[data-fingerprint]');
  let busy = false;
  async function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const response = await fetch(source, {cache:'no-store', redirect:'error'});
      if (!response.ok) return;
      const {staff} = await response.json();
      for (const label of labels) {
        const row = staff[label.dataset.fingerprint];
        label.textContent = row?.registered ? '✓ Registered' + (label.closest('summary') ? ' · '+row.registered : '') :
          row?.pending ? 'Awaiting scan' : 'Not registered';
        label.title = row?.registered || '';
        label.style.color = row?.registered ? '#176443' : '';
      }
      if (pending && !staff[pending.dataset.pendingUid]?.pending) {
        location.replace(source.replace(/\/registrations$/, '') + '#staff-' + pending.dataset.pendingUid);
      }
    } catch {
      if (pending) pending.title = 'Unable to refresh. Check your connection and sign-in.';
    } finally { busy = false; }
  }
  window.addEventListener('focus', refresh);
  window.addEventListener('pageshow', refresh);
  document.addEventListener('visibilitychange', refresh);
  if (pending) setInterval(refresh, 2500);
})();
