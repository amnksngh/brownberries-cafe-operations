let delayed;
function scan(){
  if(!/Swiggy ID:\s*1495955\b/i.test(document.body.innerText))return;
  if(!/^\/food\/(orders\/?|pastorders\/1495955\/?)$/.test(location.pathname))return;
  const found=[];
  for(const card of document.querySelectorAll('table,[role=table]')){
    const order=parseCard(card);
    if(order)found.push(order);
  }
  chrome.runtime.sendMessage({found}).catch(()=>{});
}
new MutationObserver(()=>{clearTimeout(delayed);delayed=setTimeout(scan,900)}).observe(document.body,{subtree:true,childList:true,characterData:true});
setInterval(scan,15000);
scan();
