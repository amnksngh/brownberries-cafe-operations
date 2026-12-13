chrome.storage.local.setAccessLevel({accessLevel:'TRUSTED_CONTEXTS'});
let chain=Promise.resolve();
chrome.runtime.onMessage.addListener((msg,sender)=>{
  if(!sender.url?.startsWith('https://partner.swiggy.com/food/') || !Array.isArray(msg.found))return;
  chain=chain.then(async()=>{
    const {key,enabled,last={}}=await chrome.storage.local.get(['key','enabled','last']);
    let result=[];
    for(const order of msg.found){
      const signature=JSON.stringify(order);
      let status='Preview only';
      if(enabled && key){
        if(last[order.external_id]===signature)status='Synced';
        else {
          const resp=await fetch('http://127.0.0.1:5052/cafe/swiggy/import',{method:'POST',redirect:'error',credentials:'omit',headers:{Authorization:'Bearer '+key,'Content-Type':'application/json'},body:signature,signal:AbortSignal.timeout(7000)});
          const data=await resp.json();
          status=data.message;
          if(resp.ok)last[order.external_id]=signature;
        }
      }
      result.push({order,status});
    }
    await chrome.storage.local.set({error:null,last:Object.fromEntries(Object.entries(last).slice(-100)),result,seen:Date.now()});
  }).catch(()=>chrome.storage.local.set({result:[],error:'Local connection failed. Check the server and key.',seen:Date.now()}));
});
