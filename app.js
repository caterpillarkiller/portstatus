// ==========================================================================
// app.js — USCG Port Status Map (COTP zones + sub-ports)
// --------------------------------------------------------------------------
// Each port shows three INDEPENDENT signals:
//   • fill colour   USCG status from NAVCEN: OPEN / RESTRICTED / CLOSED / UNKNOWN
//   • purple ring   pilot association has suspended/restricted traffic (data/pilot_status.json)
//   • blue halo     active NWS marine alert (fog, gale, storm...) — "conditions favour suspension"
// Hollow dots = approximate location (coordinates not yet verified).
//
// Zoom <= SUBPORT_ZOOM_THRESHOLD shows zone dots; above it shows individual ports.
// Data: api/ports.geojson (or api/ports.test.geojson with ?data=test). Refreshes every 10 min.
// ==========================================================================

const SUBPORT_ZOOM_THRESHOLD = 7;
const REFRESH_MS = 10 * 60 * 1000;
const STALE_AFTER_HOURS = 3;          // workflow runs hourly; >3 h means it has stopped or is failing

const STATUS_COLORS = {
    OPEN:       '#2e9e5b',
    RESTRICTED: '#f0a500',
    CLOSED:     '#d64541',
    UNKNOWN:    '#8a949e',
};
const STATUS_LABELS = {
    OPEN:       'Open',
    RESTRICTED: 'Open with restrictions',
    CLOSED:     'Closed',
    UNKNOWN:    'Unknown / no data',
};
const PILOT_COLOR = '#7b3fbf';
const ALERT_COLOR = '#2f7fd8';

const DATA_URL = new URLSearchParams(location.search).get('data') === 'test'
    ? 'api/ports.test.geojson' : 'api/ports.geojson';

// ---------------------------------------------------------------------------
// Utilities
// ---------------------------------------------------------------------------
function escapeHtml(value) {
    if (value === null || value === undefined) return '';
    return String(value)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function safeUrl(url) {
    // Only allow http(s) links; encode spaces etc. ("?zone=NEW YORK").
    try {
        const u = new URL(url, location.href);
        return (u.protocol === 'https:' || u.protocol === 'http:') ? u.href : '';
    } catch (e) { return ''; }
}

// Mapbox GL serialises nested objects/arrays in feature properties to JSON
// strings when features are queried (hover/click). Parse them back.
function prop(props, name, fallback) {
    const v = props[name];
    if (v === undefined || v === null || v === 'null') return fallback;
    if (typeof v === 'string' && (v.startsWith('[') || v.startsWith('{'))) {
        try { return JSON.parse(v); } catch (e) { return fallback; }
    }
    return v;
}

function formatTime(iso) {
    if (!iso) return 'Unknown';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return escapeHtml(iso);   // e.g. NAVCEN free-text dates
    return d.toLocaleString(undefined, {
        month: 'short', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZoneName: 'short'
    });
}

function hoursSince(iso) {
    const d = new Date(iso);
    return isNaN(d.getTime()) ? Infinity : (Date.now() - d.getTime()) / 3.6e6;
}

function statusBadge(status, condition) {
    const color = STATUS_COLORS[status] || STATUS_COLORS.UNKNOWN;
    let html = `<span class="badge" style="background:${color};${status === 'RESTRICTED' ? 'color:#222' : ''}">
        ${escapeHtml(STATUS_LABELS[status] || status)}</span>`;
    if (condition) {
        html += ` <span class="badge badge-outline" title="Hurricane / heavy-weather port condition">
            Condition ${escapeHtml(condition)}</span>`;
    }
    return html;
}

function extractNextUpdate(comments) {
    if (!comments) return null;
    const m = comments.match(/(?:next\s+update|reevaluation|reassessment)\s+(?:at\s+)?(\d{3,4})\s*(local|utc|zulu)?/i);
    return m ? m[1] + (m[2] ? ' ' + m[2].toUpperCase() : ' local') : null;
}

// ---------------------------------------------------------------------------
// Map init
// ---------------------------------------------------------------------------
// NB: config.js declares `const CONFIG`, and top-level const is NOT a window
// property, so `window.CONFIG` is always undefined. Use typeof instead.
if (typeof CONFIG === 'undefined' || !CONFIG.mapboxToken || !/^pk\./.test(CONFIG.mapboxToken)) {
    document.getElementById('map').innerHTML =
        '<p class="fatal"><strong>Configuration error:</strong> no valid Mapbox public token. ' +
        'Create <code>config.js</code> from <code>config.template.js</code> (see README).</p>';
    throw new Error('Mapbox token required — create config.js with CONFIG.mapboxToken');
}

mapboxgl.accessToken = CONFIG.mapboxToken;
const map = new mapboxgl.Map({
    container: 'map',
    style: 'mapbox://styles/mapbox/light-v11',
    center: [-98, 39],
    zoom: 3,
});
map.addControl(new mapboxgl.NavigationControl(), 'top-right');

let portData = null;
let popup = null;
let pinned = false;

// ---------------------------------------------------------------------------
// Popups
// ---------------------------------------------------------------------------
function pilotBlock(pilot, last) {
    let html = '';
    if (pilot) {
        html += `<div class="note note-pilot"><strong>Pilots: ${escapeHtml(pilot.status)}</strong>
            ${pilot.reason ? '— ' + escapeHtml(pilot.reason) : ''}<br>
            Since ${formatTime(pilot.start)}${pilot.end ? ' · until ' + formatTime(pilot.end) : ' · ongoing'}
            ${pilot.details ? '<br>' + escapeHtml(pilot.details) : ''}
            ${pilot.source ? '<br><span class="muted">Source: ' + escapeHtml(pilot.source) + '</span>' : ''}</div>`;
    } else if (last) {
        html += `<div class="muted small">Last pilot ${escapeHtml(last.status.toLowerCase())}:
            ${escapeHtml(last.reason)} · ${formatTime(last.start)} – ${formatTime(last.end)}</div>`;
    }
    return html;
}

function alertsBlock(alerts) {
    if (!alerts || !alerts.length) return '';
    const items = alerts.map(a => {
        const url = safeUrl(a.url);
        const label = escapeHtml(a.event);
        const future = a.onset && new Date(a.onset) > new Date();
        return `<li>${url ? `<a href="${url}" target="_blank" rel="noopener">${label}</a>` : label}
            <span class="muted">${future ? 'from ' + formatTime(a.onset) + ' ' : ''}until ${formatTime(a.ends)}</span></li>`;
    }).join('');
    return `<div class="note note-alert"><strong>NWS marine alert</strong>
        <span class="muted">(conditions may lead pilots to suspend traffic)</span><ul>${items}</ul></div>`;
}

function buildZonePopup(props) {
    const subPorts = prop(props, 'sub_ports', []);
    const counts = prop(props, 'counts', {});
    const alerts = prop(props, 'weather_alerts', []);
    const url = safeUrl(props.source_url);

    let html = `<div class="popup-content">
        <h3 class="popup-title">${escapeHtml(props.name)} <span class="muted small">(COTP zone)</span></h3>
        <div>${statusBadge(props.status, prop(props, 'port_condition', null))}
            <span class="muted small">${escapeHtml(props.marsec_level)}</span></div>
        <div class="small" style="margin-top:4px;">
            ${counts.OPEN || 0} open · ${counts.RESTRICTED || 0} restricted · ${counts.CLOSED || 0} closed
            ${counts.UNKNOWN ? ' · ' + counts.UNKNOWN + ' unknown' : ''}</div>`;

    if (props.pilot_suspended > 0) {
        html += `<div class="note note-pilot">Pilot suspension reported at ${props.pilot_suspended} port(s)</div>`;
    }
    if (alerts.length) {
        html += `<div class="note note-alert">NWS marine alerts: ${alerts.map(escapeHtml).join(', ')}</div>`;
    }

    const notable = subPorts.filter(s => s.status !== 'OPEN' || s.pilot || (s.alerts && s.alerts.length));
    if (notable.length) {
        html += `<table class="sub-table">`;
        for (const sp of notable.slice(0, 12)) {
            const color = STATUS_COLORS[sp.status] || STATUS_COLORS.UNKNOWN;
            html += `<tr><td><span class="dot" style="background:${color}"></span>${escapeHtml(sp.name)}</td>
                <td style="color:${color};font-weight:600;">${escapeHtml(sp.status)}${sp.pilot ? ' · pilots ' + escapeHtml(sp.pilot) : ''}</td></tr>`;
        }
        if (notable.length > 12) html += `<tr><td colspan="2" class="muted">…and ${notable.length - 12} more</td></tr>`;
        html += `</table>`;
    } else if (subPorts.length) {
        html += `<div class="small muted" style="margin-top:6px;">All ${subPorts.length} ports open, no alerts.</div>`;
    }

    html += `<div class="popup-time">USCG data checked: ${formatTime(props.last_checked)}</div>`;
    if (url) html += `<div class="small"><a href="${url}" target="_blank" rel="noopener">View on NAVCEN →</a></div>`;
    html += `<div class="muted small">Click the dot to zoom in.</div></div>`;
    return html;
}

function buildSubPortPopup(props) {
    const status = props.status;
    const pilot = prop(props, 'pilot', null);
    const pilotLast = prop(props, 'pilot_last', null);
    const alerts = prop(props, 'weather_alerts', []);
    const nextUpd = extractNextUpdate(props.comments);

    let html = `<div class="popup-content">
        <h3 class="popup-title">${escapeHtml(props.name)}</h3>
        <div class="muted small">${escapeHtml(props.zone_name)} COTP zone
            ${props.approx_location === true || props.approx_location === 'true'
                ? ' · <em>approximate location</em>' : ''}</div>
        <div style="margin:6px 0;">${statusBadge(status, prop(props, 'port_condition', null))}</div>`;

    if (props.comments) {
        html += `<div class="note" style="border-color:${STATUS_COLORS[status] || STATUS_COLORS.UNKNOWN}">
            <strong>USCG notes:</strong> ${escapeHtml(props.comments)}</div>`;
    }
    html += pilotBlock(pilot, pilotLast);
    html += alertsBlock(alerts);

    html += `<div class="popup-time">
        ${props.last_changed ? 'NAVCEN status date: ' + escapeHtml(props.last_changed) + '<br>' : ''}
        Checked: ${formatTime(props.last_checked)}
        ${nextUpd ? '<br>Next USCG update: ' + escapeHtml(nextUpd) : ''}</div></div>`;
    return html;
}

function showPopup(lngLat, html, pin) {
    if (popup) { const old = popup; popup = null; old.remove(); }
    // closeOnClick is off: Mapbox would otherwise close a pinned popup on the
    // very click that opened it. Clicks on empty map are handled below.
    const p = new mapboxgl.Popup({ closeButton: true, closeOnClick: false, maxWidth: '340px', focusAfterOpen: false })
        .setLngLat(lngLat).setHTML(html).addTo(map);
    p.on('close', () => { if (popup === p) { popup = null; pinned = false; } });
    popup = p;
    pinned = !!pin;
}

function hidePopup(force) {
    if (popup && (force || !pinned)) { const old = popup; popup = null; pinned = false; old.remove(); }
}

// ---------------------------------------------------------------------------
// Data → map
// ---------------------------------------------------------------------------
function enrich(features) {
    // Flat flags for paint expressions (nested arrays can't be used in expressions).
    for (const f of features) {
        const p = f.properties;
        p.has_alert = Array.isArray(p.weather_alerts) && p.weather_alerts.length > 0;
        p.pilot_active = p.type === 'sub_port' ? !!p.pilot : (p.pilot_suspended || 0) > 0;
        p.approx = !!p.approx_location;
    }
    return features;
}

function statusColorExpr() {
    return ['match', ['get', 'status'],
        'OPEN', STATUS_COLORS.OPEN, 'RESTRICTED', STATUS_COLORS.RESTRICTED,
        'CLOSED', STATUS_COLORS.CLOSED, STATUS_COLORS.UNKNOWN];
}

async function fetchData() {
    const res = await fetch(`${DATA_URL}?t=${Date.now()}`, { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    enrich(data.features);
    return data;
}

function splitSources(data) {
    return {
        zones: { type: 'FeatureCollection', features: data.features.filter(f => f.properties.type === 'cotp_zone') },
        subs:  { type: 'FeatureCollection', features: data.features.filter(f => f.properties.type === 'sub_port') },
    };
}

function addLayers(src) {
    map.addSource('cotp-zones', { type: 'geojson', data: src.zones });
    map.addSource('sub-ports', { type: 'geojson', data: src.subs });

    for (const [source, prefix, r] of [['cotp-zones', 'zone', [2, 8, 7, 11, 10, 13]],
                                       ['sub-ports', 'sub', [7, 5, 10, 7, 14, 9]]]) {
        const radius = ['interpolate', ['linear'], ['zoom'], ...r];
        // NWS alert halo (behind)
        map.addLayer({
            id: `${prefix}-alert-halo`, type: 'circle', source,
            filter: ['==', ['get', 'has_alert'], true],
            // zoom must be the top-level interpolate input, so scale the stops instead of the expression
            paint: { 'circle-radius': ['interpolate', ['linear'], ['zoom'], ...r.map((v, i) => i % 2 ? v * 1.9 : v)],
                     'circle-color': ALERT_COLOR, 'circle-opacity': 0.25,
                     'circle-stroke-color': ALERT_COLOR, 'circle-stroke-width': 1, 'circle-stroke-opacity': 0.6 },
        });
        // Main dot: filled by status; hollow if approximate location; purple ring if pilots suspended
        map.addLayer({
            id: `${prefix}-circles`, type: 'circle', source,
            paint: {
                'circle-radius': radius,
                'circle-color': ['case', ['==', ['get', 'approx'], true], '#ffffff', statusColorExpr()],
                'circle-stroke-color': ['case',
                    ['==', ['get', 'pilot_active'], true], PILOT_COLOR,
                    ['==', ['get', 'approx'], true], statusColorExpr(),
                    '#ffffff'],
                'circle-stroke-width': ['case',
                    ['==', ['get', 'pilot_active'], true], 4,
                    ['==', ['get', 'approx'], true], 3,
                    1.5],
            },
        });
        map.addLayer({
            id: `${prefix}-labels`, type: 'symbol', source,
            layout: { 'text-field': ['get', 'name'], 'text-size': prefix === 'zone' ? 11 : 10,
                      'text-offset': [0, 1.7], 'text-anchor': 'top', 'text-optional': true },
            paint: { 'text-color': '#333', 'text-halo-color': '#fff', 'text-halo-width': 1.8 },
        });
    }
    updateLayerVisibility();
}

function updateLayerVisibility() {
    const showZones = map.getZoom() <= SUBPORT_ZOOM_THRESHOLD;
    for (const suffix of ['alert-halo', 'circles', 'labels']) {
        if (map.getLayer(`zone-${suffix}`)) map.setLayoutProperty(`zone-${suffix}`, 'visibility', showZones ? 'visible' : 'none');
        if (map.getLayer(`sub-${suffix}`)) map.setLayoutProperty(`sub-${suffix}`, 'visibility', showZones ? 'none' : 'visible');
    }
}

async function loadPorts(initial) {
    try {
        portData = await fetchData();
    } catch (e) {
        console.error('Failed to load port data', e);
        if (initial) showPanelError(`Could not load port data (${e.message}).`);
        return;
    }
    const src = splitSources(portData);
    if (initial) {
        addLayers(src);
    } else {
        map.getSource('cotp-zones').setData(src.zones);
        map.getSource('sub-ports').setData(src.subs);
    }
    updateInfoPanel();
}

// ---------------------------------------------------------------------------
// Interaction: hover previews, click pins (and zooms on zones)
// ---------------------------------------------------------------------------
map.on('zoom', updateLayerVisibility);

for (const [layer, builder] of [['zone-circles', buildZonePopup], ['sub-circles', buildSubPortPopup]]) {
    map.on('mouseenter', layer, (e) => {
        map.getCanvas().style.cursor = 'pointer';
        if (!pinned) showPopup(e.features[0].geometry.coordinates, builder(e.features[0].properties), false);
    });
    map.on('mouseleave', layer, () => { map.getCanvas().style.cursor = ''; hidePopup(); });
}

map.on('click', 'sub-circles', (e) => {
    const f = e.features[0];
    showPopup(f.geometry.coordinates, buildSubPortPopup(f.properties), true);
});

map.on('click', (e) => {
    const layers = ['zone-circles', 'sub-circles'].filter(id => map.getLayer(id));
    if (!map.queryRenderedFeatures(e.point, { layers }).length) hidePopup(true);
});

map.on('click', 'zone-circles', (e) => {
    const f = e.features[0];
    hidePopup(true);
    map.easeTo({ center: f.geometry.coordinates, zoom: SUBPORT_ZOOM_THRESHOLD + 2, duration: 800 });
});

// ---------------------------------------------------------------------------
// Info panel + legend
// ---------------------------------------------------------------------------
function showPanelError(msg) {
    const panel = document.getElementById('info-panel');
    if (panel) panel.innerHTML = `<h2>🚢 US Port Status</h2><div class="warn">${escapeHtml(msg)}</div>`;
}

function updateInfoPanel() {
    const panel = document.getElementById('info-panel');
    if (!panel || !portData) return;
    const meta = portData.metadata || {};
    const navcen = meta.navcen || {};
    const subs = portData.features.filter(f => f.properties.type === 'sub_port');
    const count = s => subs.filter(f => f.properties.status === s).length;
    const pilots = subs.filter(f => f.properties.pilot_active).length;
    const alerts = subs.filter(f => f.properties.has_alert).length;

    let warn = '';
    if (navcen.ok === false) {
        warn = `Latest USCG (NAVCEN) check failed${navcen.error ? ': ' + escapeHtml(navcen.error) : ''}. Showing last known statuses.`;
    } else if (hoursSince(navcen.last_success) > STALE_AFTER_HOURS) {
        warn = `USCG statuses were last refreshed ${formatTime(navcen.last_success)} and may be out of date.`;
    }

    panel.innerHTML = `
        <h2>🚢 US Port Status</h2>
        ${warn ? `<div class="warn">⚠️ ${warn}</div>` : ''}
        <div class="small">
            <strong>${subs.length}</strong> ports ·
            <span style="color:${STATUS_COLORS.CLOSED}"><strong>${count('CLOSED')}</strong> closed</span> ·
            <span style="color:#b07a00"><strong>${count('RESTRICTED')}</strong> restricted</span><br>
            <span style="color:${PILOT_COLOR}"><strong>${pilots}</strong> pilot suspension(s)</span> ·
            <span style="color:${ALERT_COLOR}"><strong>${alerts}</strong> with NWS marine alerts</span>
        </div>
        <div class="small muted" style="margin-top:6px;">
            USCG data: ${formatTime(navcen.last_success)}<br>
            Page data built: ${formatTime(meta.generated_at)}<br>
            ${meta.approx_locations ? meta.approx_locations + ' ports at approximate locations (hollow dots)<br>' : ''}
            Zoom past level ${SUBPORT_ZOOM_THRESHOLD} or click a zone to see ports.
        </div>`;
}

function buildLegend() {
    const legend = document.getElementById('legend');
    if (!legend) return;
    let html = '<strong>USCG port status</strong>';
    for (const s of ['OPEN', 'RESTRICTED', 'CLOSED', 'UNKNOWN']) {
        html += `<div class="legend-row"><span class="legend-dot" style="background:${STATUS_COLORS[s]}"></span>${STATUS_LABELS[s]}</div>`;
    }
    html += `<div class="legend-row"><span class="legend-dot" style="background:#fff;border:3px solid ${STATUS_COLORS.OPEN}"></span>Approximate location</div>
        <strong style="display:block;margin-top:8px;">Overlays</strong>
        <div class="legend-row"><span class="legend-dot" style="background:${STATUS_COLORS.OPEN};border:4px solid ${PILOT_COLOR}"></span>Pilots suspended / restricted</div>
        <div class="legend-row"><span class="legend-dot" style="background:${ALERT_COLOR};opacity:.4"></span>NWS marine alert (fog, gale…)</div>
        <div class="muted small" style="margin-top:6px;max-width:210px;">“Condition WHISKEY–ZULU” badges are USCG hurricane / heavy-weather port conditions.</div>`;
    legend.innerHTML = html;
}

map.on('load', () => {
    buildLegend();
    loadPorts(true);
    setInterval(() => loadPorts(false), REFRESH_MS);
});
