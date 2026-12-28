(() => {
  'use strict';
  const element = document.getElementById('lake-map');
  if (!element) return;
  let map;
  let fitOnReveal;
  // Windy remains usable if Leaflet or its CDN is unavailable.
  document.querySelectorAll('[data-map-tab]').forEach(button => button.addEventListener('click', () => {
    const windy = document.getElementById('windy-map');
    if (!windy) return;
    const showWindy = button.dataset.mapTab === 'windy';
    document.querySelectorAll('[data-map-tab]').forEach(b => { b.classList.toggle('active', b === button); b.setAttribute('aria-pressed', String(b === button)); });
    element.hidden = showWindy; windy.hidden = !showWindy;
    if (showWindy && !windy.firstElementChild) {
      const frame = document.createElement('iframe'); frame.src = windy.dataset.src; frame.title = 'Windy wind map with independent forecast time controls';
      windy.appendChild(frame);
    }
    if (!showWindy && map) {
      map.invalidateSize();
      if (fitOnReveal) { fitOnReveal(); fitOnReveal = null; }
    }
  }));
  document.querySelector('[data-map-tab][aria-pressed="true"]')?.click();
  if (!window.L) return;
  const parse = id => { try { return JSON.parse(document.getElementById(id)?.textContent || '[]'); } catch { return []; } };
  const spots = parse('map-spots'), stations = parse('station-data');
  element.replaceChildren();
  map = L.map(element, {scrollWheelZoom: false, zoomControl: true, zoomSnap: .5});
  const tiles = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {maxZoom: 18, attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
  tiles.on('tileerror', () => { element.setAttribute('aria-label', 'Map tiles unavailable. Spot and station links are available in the page.'); });
  map.on('popupopen', () => element.classList.add('popup-open'));
  map.on('popupclose', () => element.classList.remove('popup-open'));
  const spotLayer = L.layerGroup().addTo(map), buoyLayer = L.layerGroup().addTo(map);
  const cardinal = value => value == null ? '—' : 'N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW'.split(' ')[Math.floor((value + 11.25) / 22.5) % 16];
  const add = (parent, tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    parent.append(node); return node;
  };
  function popup(name, lines, url, label) {
    const root = document.createElement('div'); root.className = 'map-popup';
    add(root, 'h3', '', name);
    for (const line of lines) {
      if (typeof line === 'string') { add(root, 'p', '', line); continue; }
      const row = add(root, 'p', 'map-popup-row');
      add(row, 'span', '', line[0]); add(row, 'strong', '', line[1]);
    }
    add(root, 'a', '', label).href = url;
    return root;
  }

  // A glowing shoreline for the wide view. It is simplified, so it fades before zooming in shows the difference.
  // Its colors are in styles.css so they follow the theme.
  const shore = map.createPane('shore');
  shore.style.zIndex = 250; shore.style.pointerEvents = 'none';
  const fadeShore = zoom => { shore.style.opacity = Math.max(0, Math.min(1, (10.25 - zoom) / 1.5)); };
  map.on('zoomanim', event => fadeShore(event.zoom));
  map.on('zoomend', () => fadeShore(map.getZoom()));
  if (element.dataset.outline) fetch(element.dataset.outline).then(response => response.ok ? response.json() : null).then(lake => {
    if (!lake) return;
    const line = (weight, opacity, fillOpacity = 0) => L.geoJSON(lake, {pane: 'shore', interactive: false, style: {weight, opacity, fill: fillOpacity > 0, fillOpacity}}).addTo(map);
    line(16, .05); line(9, .09); line(4, .2); line(1.2, .75, .5);
  }).catch(() => { /* The map works without the glow. */ });

  let h = new URLSearchParams(location.search).get('h') || '0';
  const shortNames = {'north-pier-two-rivers': 'Two Rivers', 'manitowoc-south-pier': 'Manitowoc', 'sheboygan-elbow': 'Elbow', 'sheboygan-blue-harbor': 'Blue Harbor'};
  const spotMarkers = new Map();
  const labelNodes = new Map();
  function updateSpot(spot, localTime = '') {
    const waves = spot.wave_ft == null ? null : `${spot.wave_ft.toFixed(1)} ft${spot.period == null ? '' : ` · ${spot.period}s`}`;
    const wind = spot.wind == null ? 'Unavailable' : `${Math.round(spot.wind)} kt ${cardinal(spot.direction)}${spot.gust == null ? '' : `, gusts ${Math.round(spot.gust)}`}`;
    const lines = [
      ...(localTime ? [localTime] : []),
      ['Waves', waves ? `${waves}${spot.wave_dir == null ? '' : ` from ${cardinal(spot.wave_dir)}`}` : 'Unavailable'],
      ['Wind', wind],
      [spot.score_label, spot.score == null ? 'Not rated' : `${spot.score}/100 ${spot.bucket}`],
      ...(spot.stale ? ['This forecast is out of date.'] : []),
    ];
    const content = popup(spot.name, lines, `/spots/${encodeURIComponent(spot.id)}?h=${encodeURIComponent(h)}`, 'Open spot page →');
    let marker = spotMarkers.get(spot.id);
    if (!marker) {
      // Build the marker once and edit its text, so an open popup and keyboard focus survive the slider.
      const root = document.createElement('div');
      add(root, 'i', 'spot-lead'); add(root, 'i', 'spot-dot');
      const label = add(root, 'span', 'spot-label');
      add(label, 'span', '', shortNames[spot.id] || spot.name);
      const icon = L.divIcon({className: 'spot-marker', html: root, iconSize: [30, 30], iconAnchor: [15, 15]});
      marker = L.marker([spot.lat, spot.lng], {icon, riseOnHover: true, zIndexOffset: 500}).bindPopup(content).addTo(spotLayer);
      spotMarkers.set(spot.id, marker);
      const nodes = {root, value: add(label, 'b'), name: ''};
      labelNodes.set(spot.id, nodes);
      // The element exists only while the marker is on the map.
      marker.on('add', () => marker.getElement().setAttribute('aria-label', nodes.name));
    }
    labelNodes.get(spot.id).value.textContent = waves || '—';
    marker.setPopupContent(content);
    labelNodes.get(spot.id).name = `${spot.name}: ${waves ? `waves ${waves}` : 'wave forecast unavailable'}`;
    marker.getElement()?.setAttribute('aria-label', labelNodes.get(spot.id).name);
  }

  // Nudge labels apart vertically and tie any that moved back to their dot.
  function spreadLabels() {
    const gap = 33;
    const rows = [...spotMarkers].map(([id, marker]) => ({root: labelNodes.get(id).root, y: map.latLngToLayerPoint(marker.getLatLng()).y})).sort((a, b) => a.y - b.y);
    const groups = [];
    for (const row of rows) {
      groups.push({rows: [row], top: row.y});
      while (groups.length > 1) {
        const last = groups.at(-1), before = groups.at(-2), size = before.rows.length;
        if (before.top + size * gap <= last.top) break;
        before.top = (before.top * size + (last.top - size * gap) * last.rows.length) / (size + last.rows.length);
        before.rows.push(...last.rows); groups.pop();
      }
    }
    for (const group of groups) group.rows.forEach((row, index) => {
      const shift = group.top + index * gap - row.y;
      row.root.style.setProperty('--shift', `${shift.toFixed(1)}px`);
      row.root.style.setProperty('--lead', Math.abs(shift) > 7 ? `${Math.hypot(20, shift).toFixed(1)}px` : '0px');
      row.root.style.setProperty('--angle', `${Math.atan2(shift, -20).toFixed(3)}rad`);
    });
  }

  const points = [];
  for (const spot of spots) {
    updateSpot(spot, element.dataset.when || '');
    points.push([spot.lat, spot.lng]);
  }
  map.on('zoomend viewreset', spreadLabels);
  document.addEventListener('forecast:change', event => {
    if (!Array.isArray(event.detail?.snapshot?.map_spots)) return;
    h = String(event.detail.hour);
    for (const spot of event.detail.snapshot.map_spots) updateSpot(spot, event.detail.snapshot.local_label || '');
  });
  for (const station of stations) {
    const icon = L.divIcon({className: 'buoy-marker' + (station.rest ? ' resting' : ''), html: '<i></i>', iconSize: [26, 26], iconAnchor: [13, 13]});
    const readings = [];
    const wind = station.measurements.wind_kts, wave = station.measurements.wave_height_m, water = station.measurements.water_temp_c;
    const day = new Date(station.last_seen).toLocaleDateString([], {month: 'short', day: 'numeric', ...(station.rest === 'winter' ? {} : {year: 'numeric'})});
    const observed = reading => `${reading.status} · ${new Date(reading.time).toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'})}`;
    if (station.rest) readings.push(station.rest === 'winter' ? `Out for the winter. Usually back ${station.returns}.` : 'Not reporting.', `Last reading ${day}.`);
    if (wave) readings.push(['Waves', `${(wave.value * 3.28084).toFixed(1)} ft`], observed(wave));
    if (wind) readings.push(['Wind', `${Math.round(wind.value)} kt`], observed(wind));
    if (!wave && !wind && water) readings.push(['Water', `${Math.round(water.value * 1.8 + 32)} °F`], observed(water));
    if (!readings.length) readings.push('No recent readings. Station is still shown for reference.');
    // Each direction retains its own timestamp in the station card.
    L.marker([station.lat, station.lng], {icon, title: `${station.name} (${station.id})`}).bindPopup(popup(station.name, readings, `/buoys#station-${station.id}`, 'View observations →')).addTo(buoyLayer);
  }
  const allPoints = [...points, ...stations.map(s => [s.lat, s.lng])];
  const fit = coords => { if (coords.length) map.fitBounds(coords, {paddingTopLeft: [35, 35], paddingBottomRight: [35, 60], maxZoom: 10}); else map.setView([44, -87], 7); };
  // Fit a hidden map after its first reveal, when its dimensions are available.
  if (element.hidden) fitOnReveal = () => fit(points.length ? points : allPoints);
  else fit(points.length ? points : allPoints);
  const overlays = {'Buoys & stations': buoyLayer};
  if (spots.length) overlays['Surf spots'] = spotLayer;
  L.control.layers(null, overlays, {collapsed: true}).addTo(map);
  if (points.length) {
    const control = L.control({position: 'bottomleft'});
    control.onAdd = () => {
      const button = L.DomUtil.create('button', 'map-extent-button'); button.type = 'button'; button.textContent = 'Show offshore buoys';
      let offshore = false;
      L.DomEvent.disableClickPropagation(button);
      button.addEventListener('click', () => { offshore = !offshore; fit(offshore ? allPoints : points); button.textContent = offshore ? 'Focus on our spots' : 'Show offshore buoys'; });
      return button;
    };
    control.addTo(map);
  }
})();
