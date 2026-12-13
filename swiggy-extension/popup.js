const el=id=>document.getElementById(id);
chrome.storage.local.get(['enabled','result','seen','error','key']).then(s=>{
 el('enabled').checked=!!s.enabled;
 if(s.key)el('key').placeholder='Key saved';
 el('status').textContent=(s.seen?'Last scan '+new Date(s.seen).toLocaleTimeString():'Waiting for Swiggy')+'\n'+(s.result?.length?s.result.map(({order:o,status})=>[o.external_id,o.stage,status,...o.lines.map(l=>l.name+' × '+l.quantity+' ₹'+l.amount)].join('\n')).join('\n\n'):s.error||'No readable order visible.');
});
el('save').onclick=async()=>{const key=el('key').value.trim();await chrome.storage.local.set({enabled:el('enabled').checked,...(key?{key,last:{}}:{})});window.close()};
