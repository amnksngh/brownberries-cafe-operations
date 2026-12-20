(() => {
  const root = document.querySelector('#nav-groups');
  const save = document.querySelector('#save-menu-order');
  const status = document.querySelector('#order-status');
  let dirty = false, busy = false;
  const changed = () => {
    dirty = true;
    save.disabled = false;
    status.textContent = 'Unsaved order';
  };
  root.addEventListener('click', e => {
    if (busy) return;
    const btn = e.target.closest('.nav-sort-up,.nav-sort-down');
    if (!btn) return;
    const row = btn.closest('tr,section');
    const up = btn.matches('.nav-sort-up');
    const next = up ? row.previousElementSibling : row.nextElementSibling;
    if (!next) return;
    if (up) next.before(row); else next.after(row);
    changed();
  });
  root.addEventListener('pointerdown', e => {
    const handle = e.target.closest('.drag-nav');
    if (!handle || busy || !e.isPrimary || e.button !== 0) return;
    e.preventDefault();
    const row = handle.closest('tr,section');
    const parent = row.parentElement;
    const start = row.getBoundingClientRect();
    const offset = e.clientY - start.top;
    const id = e.pointerId;
    root.setPointerCapture(id);
    row.classList.add('moving');
    let y = e.clientY, frame;
    function move(ev) { if (ev.pointerId === id) y = ev.clientY; }
    function tick() {
      const dy = y < 95 ? -14 : y > innerHeight-65 ? 14 : 0;
      if (dy) window.scrollBy(0,dy);
      const before = row.previousElementSibling, after = row.nextElementSibling;
      const point = y - offset;
      if (before && point < before.getBoundingClientRect().top + before.offsetHeight/2) {
        parent.insertBefore(row,before); changed();
      } else if (after && point > row.getBoundingClientRect().top + after.offsetHeight/2) {
        parent.insertBefore(after,row); changed();
      }
      frame = requestAnimationFrame(tick);
    }
    function end(ev) {
      if (ev.pointerId !== id) return;
      cancelAnimationFrame(frame);
      row.classList.remove('moving');
      root.removeEventListener('pointermove',move);
      root.removeEventListener('lostpointercapture',end);
    }
    root.addEventListener('pointermove',move);
    root.addEventListener('lostpointercapture',end);
    tick();
  });
  save.onclick = async () => {
    if (busy) return;
    const groups = Array.from(root.children, group => ({
      id:Number(group.dataset.groupId),
      sections:Array.from(group.querySelectorAll('tr[data-section-id]'), row=>Number(row.dataset.sectionId))
    }));
    busy = save.disabled = true;
    status.textContent = 'Saving…';
    try {
      const response = await fetch(save.dataset.url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({groups})});
      if (!response.headers.get('content-type')?.includes('application/json')) throw Error('Sign in again and retry.');
      const result = await response.json();
      if (!result.ok) throw Error(result.error || 'Could not save order.');
      groups.forEach((g,i)=>{
        document.querySelector('#nav-group-'+g.id).elements.display_order.value=(i+1)*10;
        g.sections.forEach((sid,j)=>document.querySelector('#nav-section-'+sid).elements.display_order.value=(j+1)*10);
      });
      dirty = false;
      status.textContent='Menu order saved';
    } catch(error) { status.textContent = error.message; }
    finally { busy=false; save.disabled=!dirty; }
  };
  window.addEventListener('beforeunload', e=>{ if (dirty) {e.preventDefault();e.returnValue='';} });
})();
