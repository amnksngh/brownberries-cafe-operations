function parseCard(card) {
  const text = card.innerText.replace(/\s+/g,' ').trim();
  const match = text.match(/#\s*(\d{8,20})(?:\s+(\d{4}))?\s+(DELIVERED|CANCELLED|PREPARING|ACCEPTED|READY|PICKED UP)\b/i);
  if (!match || text.match(/#\s*\d{8,20}/g).length!==1) return;
  const id=match[1]+(match[2]||''), stage=match[3].toLowerCase().replace(' ','_');
  const lines=[];
  for(const row of card.querySelectorAll('tr,[role=row]')){
    const cells=Array.from(row.querySelectorAll('td,[role=cell]'),c=>c.innerText.replace(/\s+/g,' ').trim());
    const q=cells[1]?.match(/^[x×]\s*(\d+)$/i);
    if(!q) continue;
    const price=cells[2]?.match(/^₹\s*([\d,]+(?:\.\d{1,2})?)$/);
    if(!price || !cells[0] || cells.length!==3) return;
    lines.push({name:cells[0],quantity:Number(q[1]),amount:price[1].replaceAll(',','')});
  }
  const field=label=>text.match(new RegExp(label+'\\s*:?\\s*₹\\s*([0-9,]+(?:\\.[0-9]{1,2})?)','i'))?.[1].replaceAll(',','');
  const bill={subtotal:field('Bill Sub Total'),packing:field('Packing Charges'),discount:field('Discount'),service:field('Service Charges'),restaurant_tax:field('Rx Payable GST'),platform_tax:field('Swiggy Payable GST'),total:field('item\\(s\\) for'),collect:field('Amount To Be Collected')};
  const count=text.match(/(\d+)\s*item\(s\) for/i);
  if(stage!=='cancelled' && (!lines.length || !count || ![lines.length,lines.reduce((n,x)=>n+x.quantity,0)].includes(+count[1]))) return;
  return {external_id:id,stage,lines,bill};
}
if(typeof module!=='undefined') module.exports=parseCard;
