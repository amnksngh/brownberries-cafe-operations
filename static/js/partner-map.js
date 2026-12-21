(() => {
  const lat = document.querySelector('#partner-lat');
  const lng = document.querySelector('#partner-lng');
  const link = document.querySelector('#partner-directions');
  const status = document.querySelector('#pin-status');
  const pinButton = document.querySelector('#load-pin-map');
  let map, marker;
  function coordinates() {
    if (!lat.value || !lng.value || !lat.validity.valid || !lng.validity.valid) return null;
    return [lat.valueAsNumber,lng.valueAsNumber];
  }
  function refresh(recenter=true) {
    const point = coordinates();
    link.hidden = !point;
    status.textContent = point ? 'Save the business to keep this pin.' :
      (lat.value || lng.value ? 'Enter both valid coordinates.' : 'No pin saved for this form.');
    if (point) link.href = 'https://www.google.com/maps/dir/?api=1&destination='+point.join(',');
    if (!map) return;
    if (!point) {
      marker?.remove();
      marker=null;
      return;
    }
    if (!marker) {
      const icon=L.divIcon({className:'partner-pin',html:'<span></span>',iconSize:[28,28],iconAnchor:[14,28]});
      marker=L.marker(point,{draggable:true,icon,title:'Delivery entrance'}).addTo(map);
      marker.on('dragend',()=>place(marker.getLatLng()));
    }
    marker.setLatLng(point);
    if (recenter) map.setView(point,Math.max(16,map.getZoom()));
  }
  function place(point) {
    lat.value=point.lat.toFixed(7);
    lng.value=point.wrap().lng.toFixed(7);
    refresh(false);
  }
  for (const field of [lat,lng]) field.addEventListener('input',()=>refresh());
  document.querySelector('#clear-partner-pin').onclick=()=>{lat.value=lng.value='';refresh();};
  pinButton.onclick=()=>{
    if (!window.L) {
      status.textContent='Map unavailable. Enter coordinates instead.';
      return;
    }
    pinButton.hidden=true;
    document.querySelector('#partner-map').hidden=false;
    const point=coordinates();
    map=L.map('partner-map',{scrollWheelZoom:false}).setView(point||[25.20799,80.87374],point?17:14);
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{
      maxZoom:19,attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>'
    }).on('tileerror',()=>{status.textContent='Map tiles unavailable. You can still enter coordinates.';}).addTo(map);
    map.on('click',event=>place(event.latlng));
    refresh();
  };
  refresh();
  if (coordinates()) status.textContent='Saved delivery entrance';
})();
