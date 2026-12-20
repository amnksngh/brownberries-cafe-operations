(function () {
  "use strict";

  function isSubsequence(needle, haystack) {
    let position = 0;
    for (let index = 0; index < haystack.length && position < needle.length; index += 1) {
      if (haystack[index] === needle[position]) position += 1;
    }
    return position === needle.length;
  }

  function fuzzyMatch(query, blob) {
    if (!query) return true;
    const terms = query.split(/\s+/).filter(Boolean);
    const parts = blob.split(/\s+/).filter(Boolean);
    return terms.every((term) => {
      if (blob.includes(term)) return true;
      return parts.some((part) => {
        const prefix = term.length === 1 ? term : term.slice(0, 2);
        return isSubsequence(term, part) || part.startsWith(prefix);
      });
    });
  }

  function create(options) {
    const root = options.root;
    if (!root) return null;
    const searchInput = options.searchInput || null;
    const clearButton = options.clearButton || null;
    const emptyResults = options.emptyResults || null;
    const itemSelector = options.itemSelector;

    const layout = JSON.parse(root.querySelector('.dish-layout').textContent);
    const cards = [...document.querySelectorAll(itemSelector)];
    const grid = cards[0]?.parentElement;
    const trigger = root.querySelector('.items-trigger');
    const sheet = root.querySelector('dialog');
    const index = sheet.querySelector('.dish-index');
    // Sticky headers use backdrop-filter, which anchors fixed children to the header.
    const dock = document.getElementById('dock-menu-action');
    if (dock) trigger.remove();
    else document.body.append(trigger);
    const nodes = [];
    const remaining = new Set(cards);
    const collections = [];
    const tokens = new Map(cards.map(card=>[card,card.dataset.menuNav.split('|')]));
    function node(tag,cls,text) {
      const el = document.createElement(tag);
      el.className=cls;
      el.textContent=text;
      return el;
    }
    function jump(target) {
      sheet.close();
      document.activeElement?.blur();
      requestAnimationFrame(()=>{
        const top = () => Math.max(0,...[...document.querySelectorAll('.topbar,.qr-menu-header')]
          .filter(el=>['sticky','fixed'].includes(getComputedStyle(el).position)).map(el=>el.getBoundingClientRect().bottom));
        const align = () => window.scrollBy({top:target.getBoundingClientRect().top-top()-10,behavior:'instant'});
        align();
        window.setTimeout(align,240);
      });
    }
    function shortcut(label, count, sub, fn) {
      const button = node('button',sub?'dish-child':'dish-parent',label);
      button.type='button';
      button.append(node('span','dish-count',String(count)));
      button.onclick=fn;
      index.append(button);
    }
    function group(label, sections) {
      const all=sections.flatMap(s=>s.cards);
      if(!all.length) return;
      const title=node('h2','dish-heading',label);
      title.append(node('span','dish-count',String(all.length)));
      grid.append(title);
      nodes.push([title,all]);
      shortcut(label,all.length,false,()=>{reset();jump(title);});
      for(const section of sections) {
        const container=section.label && section.cards.length===1
          ? node('section','dish-single','') : grid;
        if(container!==grid) grid.append(container);
        if(section.label) {
          const sub=node('h3','dish-subheading',section.label);
          container.append(sub);
          nodes.push([sub,section.cards]);
          shortcut(section.label,section.cards.length,true,()=>{reset();jump(sub);});
        }
        for(const card of section.cards) {
          card.dataset.searchGroup=label+' '+section.label;
          const img = card.querySelector('img.item-image');
          if(img) {
            const fallback=()=>{
              img.replaceWith(node('div','item-image placeholder','Brownberries'));
            };
            img.addEventListener('error',fallback,{once:true});
            if(img.complete && !img.naturalWidth) fallback();
          }
          const copy=card.querySelector('.item-short');
          if(copy && copy.textContent.trim().length>100) {
            const more=node('button','dish-read-more','Read more');
            more.type='button';
            more.setAttribute('aria-expanded','false');
            copy.classList.add('dish-truncated');
            copy.after(more);
            more.onclick=()=>{
              const short=copy.classList.toggle('dish-truncated');
              more.textContent=short?'Read more':'Show less';
              more.setAttribute('aria-expanded',String(!short));
            };
          }
          container.append(card);
        }
      }
    }
    for(const g of layout) {
      const sections=[];
      for(const s of g.sections) {
        const token=g.key+':'+s.key;
        const matches=cards.filter(c=>tokens.get(c).includes(token));
        if(s.kind!=='catalog') {
          if(s.kind!=='all_items' && matches.length) collections.push({label:s.label,matches});
          continue;
        }
        const rows=matches.filter(c=>remaining.delete(c));
        if(rows.length) sections.push({label:s.key==='__direct__'?'':s.label,cards:rows});
      }
      group(g.label,sections);
    }
    group('Other items',[{label:'',cards:[...remaining]}]);
    let selected=null;
    const restore=node('button','dish-restore','');
    restore.type='button';
    restore.hidden=true;
    restore.onclick=()=>{reset();jump(grid);};
    grid?.before(restore);
    if(collections.length) {
      index.append(node('p','dish-extra','Collections'));
      collections.forEach(c=>shortcut(c.label,c.matches.length,false,()=>{
        reset();
        selected=new Set(c.matches);
        restore.textContent=c.label+' · Show all items ×';
        restore.hidden=false;
        applyFilters();
        jump(restore);
      }));
    }
    function syncSearchClear() {
      clearButton?.classList.toggle('hidden',!(searchInput?.value || '').trim());
    }
    function applyFilters() {
      const query=(searchInput?.value||'').trim().toLowerCase();
      let shown=0;
      for(const card of cards) {
        const d=card.dataset;
        const blob=[d.name,d.short,d.type,d.cats,d.searchGroup,d.tags?.split(',').filter(s=>!s.trim().startsWith('#')).join(' ')].join(' ').toLowerCase();
        const match=(!selected||selected.has(card)) && fuzzyMatch(query,blob);
        card.style.display=match?'':'none';
        if(match) shown++;
      }
      for(const [title,rows] of nodes) {
        const count=rows.filter(c=>c.style.display!=='none').length;
        title.hidden=!count;
        const counter=title.querySelector('.dish-count');
        if(counter) counter.textContent=count;
      }
      emptyResults?.classList.toggle('hidden',shown>0);
      syncSearchClear();
    }
    function reset(){
      if(searchInput) searchInput.value='';
      selected=null;
      restore.hidden=true;
      applyFilters();
    }
    function openCategories() {
      if (!cards.length || sheet.open) return;
      sheet.showModal();
      index.scrollTop=0;
    }
    if (dock) {
      dock.setAttribute('aria-haspopup','dialog');
      dock.querySelector('.qr-dock-meta').textContent='Categories';
      dock.addEventListener('click',()=>{
        // Let the ordering view reveal the menu before opening its dialog.
        requestAnimationFrame(openCategories);
      });
    } else {
      trigger.hidden=!cards.length;
      trigger.onclick=openCategories;
    }
    sheet.querySelector('header button').onclick=()=>sheet.close();
    sheet.onclick=e=>{if(e.target===sheet) sheet.close();};
    searchInput?.addEventListener('input',applyFilters);
    clearButton?.addEventListener('click',()=>{reset();searchInput?.focus();});
    applyFilters();
    return {applyFilters,syncSearchClear};
  }
  window.BrownberriesMenuNavigation={create};
})();
