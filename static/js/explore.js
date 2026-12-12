/**
 * explore.js — Tile coverage map and exploration route generation
 *
 * Two-phase compute:
 *   Phase 1  Worker runs flood-fill + TSP client-side.  Each result is a
 *            dashed "straight-line preview" badge with a "Plot road route" button.
 *   Phase 2  User clicks the button → POST /api/exploration/route → iterative
 *            distance refinement → solid polyline + surface breakdown badge.
 */

const api = new APIClient('/api');
let map = null;
let tileLayer = null;          // visited-tile coverage grid (primary zoom)
let tileLayerSecondary = null; // visited-tile coverage grid (secondary zoom, "both" mode)
let newTilesLayer = null;   // green highlight for tiles a route will claim
let routeLayer = null;
let waypointMarkers = null;
let startMarker = null;
let endMarker = null;
let coverageData = null;
let coverageDataSecondary = null;
let explorationWorker = null;

// #491: rider-drawn target area — a box [south, west, north, east], a
// polygon [[lat, lon], ...] (3+ corners, open ring), or null.
let selectedArea = null;

// Coverage endpoints reject a bbox wider than 0.5 degrees per side
// (app/api/planner_bp.py MAX_BBOX_DEGREES, #481) to bound Overpass/graph
// cost. A point-to-point route between far-apart start/end pins can easily
// exceed that on the straight-line bbox, so kept a hair under so tiled
// corridor boxes clear the backend check with margin. computeCorridorBoxes()
// below subtracts the CORRIDOR_BUFFER_MILES padding from this value *before*
// splitting (#584) so the padding stays a genuine safety margin instead of
// being added on top of an already-max-sized box.
const COVERAGE_MAX_BBOX_DEGREES = 0.45;
const CORRIDOR_BUFFER_MILES = 3;

// Loop/out-and-back coverage is fetched from a square region around the start
// point sized by the route generator's own reach radius (see
// computeRadiusBoxes()) rather than the corridor's line-split. A square grid
// grows O(n^2) with radius where the corridor's line-split only grows O(n), so
// this caps the grid at MAX_RADIUS_GRID_DIM x MAX_RADIUS_GRID_DIM boxes to keep
// worst-case concurrent Overpass-backed requests (long distance slider + "both"
// zoom mode) bounded on the Pi — beyond this, the fetched coverage area is
// clamped smaller than the true reach radius (route generation still targets
// the full requested distance; only "new tile" targeting precision near the far
// edge is affected).
const MAX_RADIUS_GRID_DIM = 3;
// Rounding step (miles) applied to the reach radius before computing boxes, so
// small slider/duration nudges that round to the same value reuse
// _corridorCoverageCache instead of missing on every debounced settle.
const RADIUS_ROUNDING_MILES = 2;

// #540 — point-to-point origin/destination already impose a natural minimum
// route length; only requests whose target distance is this multiple beyond
// the *efficient* (routed) origin->destination distance count as "wild" and
// should trigger frontier/infill padding expansion. See
// plans/v0.19.0/POINT_TO_POINT_DISTANCE_TOLERANCE.md.
const PTP_WILD_MULTIPLIER = 2.0;
// Efficient point-to-point routed distance for the current generation cycle,
// computed once in generateRoute() and reused by plotRoadRoute() for every
// direction's badge — null when not point-to-point or the lookup failed.
let _ptpEfficientKm = null;

// Memoizes the ORS pre-flight call above across repeat "Generate route"
// clicks with unchanged start/end pins — that call is a live ORS round trip
// purely to learn the direct routed distance, and re-running it on every
// click (even with identical pins) was pure waste. Short session TTL since
// activity/road data isn't expected to change mid-session.
let _ptpEfficientKmCache = null; // { key, distanceKm, expiresAt }
const PTP_EFFICIENT_KM_CACHE_TTL_MS = 5 * 60 * 1000;

function ptpEfficientKmCacheKey(startPos, endPos) {
    return `${startPos.lat.toFixed(5)},${startPos.lng.toFixed(5)}|${endPos.lat.toFixed(5)},${endPos.lng.toFixed(5)}`;
}

// Area drawing: null (off) | 'rect' (press-drag a box) | 'polygon' (click
// corners). `isDrawingArea` mirrors `drawAreaMode !== null`.
let isDrawingArea = false;
let drawAreaMode = null;
let drawAreaLayer = null;      // the finished (or in-progress) area shape
let _drawStartLatLng = null;   // rect: where the drag started
let _rectPointerId = null;     // rect: the pointer drawing the box (#674)
let _suppressMapClickUntil = 0; // ms timestamp: ignore the click a draw-drag ends in
let _polyPts = [];             // polygon: corners placed so far (L.LatLng)
let _polyPreview = null;       // polygon: dashed line from last corner to cursor
let _polyVertices = null;      // polygon: corner markers (first one closes)
const MAX_POLYGON_VERTICES = 40;   // matches the API's limit
const AREA_STYLE = { color: '#0B6FA6', weight: 2, fillOpacity: 0.08, dashArray: '4,4' };

// Phase-1 candidate lists per direction, for iterative refinement.
// { NE: [zoneList, ...], SE: [...], ... }
let _phase1Candidates = {};

// #453: current wind, fetched once per session and reused across route
// generations rather than re-fetched per click.
let _sessionWind = undefined; // undefined = not yet fetched, null = unavailable

// Whether the most recent successful loadCoverage() used corridor mode
// (far-apart point-to-point pins — see computeCorridorBoxes). Passed to the
// worker so it can skip scanning quadrants that a narrow corridor bbox
// essentially never has real candidates in — a distinct, much wider
// viewport bbox (close-together pins) can have genuinely different
// candidate clusters in multiple quadrants, so this restriction only
// applies to the corridor case, not point-to-point generally.
let _coverageIsCorridor = false;

// Per-corridor-box coverage responses, cached client-side for the
// duration of the page session — re-placing one pin (e.g. dragging the end
// point) commonly leaves several corridor boxes unchanged, so this avoids
// re-fetching boxes whose bounds haven't moved. Cleared on an explicit
// "clear cache" action (server-side invalidation already implies these are
// stale); a full page reload also clears it since it's in-memory only.
// Capped (#661): keys are exact box coordinates, so a long session kept
// adding entries, each a full `visited` dict.
const CORRIDOR_CACHE_MAX_ENTRIES = 30;
let _corridorCoverageCache = new window.ExploreRefine.LruMap(CORRIDOR_CACHE_MAX_ENTRIES);
// Roadless (water) responses for a whole box set, keyed by zoom + every
// box's bounds. Since #604 the box set goes out as one request, so this
// caches the whole set rather than per box (the server caches water per
// snapped grid cell, which is where the per-box reuse happens now).
let _corridorRoadlessCache = new window.ExploreRefine.LruMap(CORRIDOR_CACHE_MAX_ENTRIES);

// #604 — the in-flight roadless (water) lookup for the current
// loadCoverage(), or null once it has resolved. Generate waits on it for up
// to ROADLESS_WAIT_MS so routes aren't scored without water exclusion just
// because the lookup trailed coverage by a few seconds.
let _roadlessPending = null;
const ROADLESS_WAIT_MS = 8000;
// Mirrors MAX_ROADLESS_BOXES in app/api/planner_bp.py — a longer
// point-to-point corridor is split into several requests of this size.
const ROADLESS_MAX_BOXES_PER_REQUEST = 16;

// Guards against a slow, now-superseded loadCoverage() response overwriting
// state set by a newer call (e.g. the user repositioned a pin again before
// the first request returned).
let _coverageRequestId = 0;
// Bumped on every loadCoverage() call, before its async target-distance
// lookup, so an older call that finishes that lookup late gives up.
let _coverageCallSeq = 0;
// Inputs (mode, start/end, route type, box set) of the coverage currently
// rendered. A map pan/zoom (e.g. our own fitBounds after Generate) used to
// re-fetch and re-render it — wiping the candidate/claimed tile highlights —
// even in loop/corridor mode, where coverage doesn't depend on the viewport.
let _renderedCoverageKey = null;
let _coverageLoading = false;

// Route generation runs. Every worker request carries a runId and the worker
// echoes it back, so messages from an abandoned run are dropped instead of
// being mixed into the current one. Phase-2 road plotting checks it too.
let _runSeq = 0;
let _generating = false;

/**
 * Fetch current wind conditions once per session for the worker's
 * headwind-out/tailwind-back tie-break (#453). Failure is silent — the
 * worker falls back to its current (non-wind-aware) behavior when wind is
 * unavailable, matching the acceptance criteria.
 */
async function getSessionWind() {
    if (_sessionWind !== undefined) return _sessionWind;
    try {
        const res = await api.getWeather();
        const current = res && res.current;
        if (current && current.wind_direction_deg != null && current.wind_speed_kph != null) {
            _sessionWind = { windDirectionDeg: current.wind_direction_deg, windSpeedKph: current.wind_speed_kph };
        } else {
            _sessionWind = null;
        }
    } catch {
        _sessionWind = null;
    }
    return _sessionWind;
}

document.addEventListener('DOMContentLoaded', () => {
    initMap();
    initWorker();
    initAchievementToggles();
    initObjectiveControls();
    document.getElementById('coverage-type-select').addEventListener('change', () => {
        updateOptimizeForUi();
        if (startMarker) debouncedLoadCoverage();
    });
    document.getElementById('clear-cache-btn').addEventListener('click', clearCache);
    document.getElementById('generate-route-btn').addEventListener('click', generateRoute);
    document.getElementById('workout-combo-btn').addEventListener('click', generateWorkoutCombo);
    document.getElementById('location-search-btn').addEventListener('click', searchLocation);
    document.getElementById('location-search-input').addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); searchLocation(); }
    });
    const useLocationBtn = document.getElementById('use-my-location-btn');
    if (window.isSecureContext) {
        useLocationBtn.addEventListener('click', useMyLocation);
    } else {
        // Geolocation is unavailable on insecure origins (no HTTPS/localhost) — the
        // browser denies it instantly with no permission prompt, so hide the button
        // rather than let it fail confusingly (#526).
        useLocationBtn.style.display = 'none';
    }
    document.getElementById('route-type-select').addEventListener('change', onRouteTypeChange);
    document.getElementById('end-search-btn').addEventListener('click', searchEndLocation);
    document.getElementById('end-search-input').addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); searchEndLocation(); }
    });
    initDistanceSlider();
    initDurationSlider();
    document.getElementById('target-type-select').addEventListener('change', onTargetTypeChange);
    document.getElementById('draw-area-btn').addEventListener('click', () => toggleDrawArea('rect'));
    document.getElementById('draw-polygon-btn').addEventListener('click', () => toggleDrawArea('polygon'));
    document.addEventListener('keydown', (e) => {
        if (!isDrawingArea) return;
        if (e.key === 'Escape') {
            cancelAreaDrawing();
        } else if (e.key === 'Enter' && drawAreaMode === 'polygon') {
            e.preventDefault();
            finishPolygon();
        }
    });
    document.getElementById('clear-area-btn').addEventListener('click', clearArea);
    initTooltips();
    updateWorkflowState();
});

// ── Bootstrap tooltips (#360 help icon) ────────────────────────

function initTooltips() {
    if (typeof bootstrap === 'undefined' || !bootstrap.Tooltip) return;
    document.querySelectorAll('[data-bs-toggle="tooltip"]').forEach((el) => {
        new bootstrap.Tooltip(el);
    });
}

// ── Distance unit display ──────────────────────────────────────

function initDistanceSlider() {
    const unit = window.getDistanceUnit ? window.getDistanceUnit() : 'km';
    document.getElementById('distance-unit-label').textContent = unit;
    const slider = document.getElementById('distance-slider');
    updateDistanceDisplay(slider.value);
    // Bound here instead of an inline oninput="" attribute so CSP
    // script-src can drop 'unsafe-inline' — #475.
    slider.addEventListener('input', () => {
        updateDistanceDisplay(slider.value);
        // Loop/out-and-back coverage area depends on target distance (see
        // loadCoverage()) — reload so it tracks the new value. Guarded on
        // startMarker like every other debouncedLoadCoverage() call site
        // (setStart/setEnd) so this is a no-op before a start point exists.
        if (startMarker) debouncedLoadCoverage();
    });
}

function updateDistanceDisplay(kmValue) {
    document.getElementById('distance-value').textContent =
        window.formatDistance ? window.formatDistance(parseFloat(kmValue), 1) : `${kmValue} km`;
}

// ── Duration-based target (#490) ────────────────────────────────
//
// Duration is converted to a distance budget using the rider's own
// historical average speed (GET /api/stats → summary.avg_speed_mph),
// falling back to a configured default (exploration.default_speed_kmh in
// config.yaml, surfaced as default_speed_mph) when there's no ride history
// to average. The worker pipeline is unaware of duration — it only ever
// receives a computed distanceKm, same as the distance-slider path.

let _avgSpeedKmhPromise = null;

async function getAvgSpeedKmh() {
    if (!_avgSpeedKmhPromise) {
        _avgSpeedKmhPromise = (async () => {
            const FALLBACK_KMH = 18;
            try {
                const stats = await api.getStats();
                const summaryMph = stats.data && stats.data.summary && stats.data.summary.avg_speed_mph;
                const defaultMph = (stats.data && stats.data.default_speed_mph) || stats.default_speed_mph;
                const mph = (summaryMph && summaryMph > 0) ? summaryMph : defaultMph;
                return (mph && mph > 0) ? mph * 1.60934 : FALLBACK_KMH;
            } catch (e) {
                return FALLBACK_KMH;
            }
        })();
    }
    return _avgSpeedKmhPromise;
}

function onTargetTypeChange() {
    const isDuration = document.getElementById('target-type-select').value === 'duration';
    document.getElementById('distance-target-group').classList.toggle('d-none', isDuration);
    document.getElementById('duration-target-group').classList.toggle('d-none', !isDuration);
    if (isDuration) updateDurationHint();
    // Switching between distance/duration targets changes which control
    // resolveTargetDistanceKm() reads — reload loop/out-and-back coverage so
    // it's sized against the now-active target.
    if (startMarker) debouncedLoadCoverage();
}

function initDurationSlider() {
    const slider = document.getElementById('duration-slider');
    document.getElementById('duration-value').textContent = slider.value;
    slider.addEventListener('input', () => {
        document.getElementById('duration-value').textContent = slider.value;
        updateDurationHint();
        if (startMarker) debouncedLoadCoverage();
    });
}

async function updateDurationHint() {
    const hintEl = document.getElementById('duration-speed-hint');
    hintEl.textContent = 'Estimating distance from your average speed…';
    const minutes = parseFloat(document.getElementById('duration-slider').value);
    const speedKmh = await getAvgSpeedKmh();
    const distanceKm = (minutes / 60) * speedKmh;
    const distanceLabel = window.formatDistance ? window.formatDistance(distanceKm, 1) : `${distanceKm.toFixed(1)} km`;
    const speedLabel = window.formatSpeed ? window.formatSpeed(speedKmh, 1) : `${speedKmh.toFixed(1)} km/h`;
    hintEl.textContent = `≈ ${distanceLabel} at your average ${speedLabel}`;
}

/** Resolve the current distance-slider or duration-slider control into a distanceKm target for the worker. */
async function resolveTargetDistanceKm() {
    if (document.getElementById('target-type-select').value === 'duration') {
        const minutes = parseFloat(document.getElementById('duration-slider').value);
        const speedKmh = await getAvgSpeedKmh();
        return (minutes / 60) * speedKmh;
    }
    return parseFloat(document.getElementById('distance-slider').value);
}

/**
 * Phrases a distanceKm target for a user-facing message, crediting the
 * duration-mode conversion (#490) when it's active — a rider who picked a
 * TIME target should never see a message talk about "your distance target"
 * as if they'd typed a km/mile number themselves; it's a budget the app
 * derived from their average speed, not something they set directly.
 */
function targetDistancePhrase(targetKm) {
    const km = window.formatDistance ? window.formatDistance(targetKm, 1) : `${targetKm.toFixed(1)} km`;
    if (document.getElementById('target-type-select').value === 'duration') {
        const minutes = document.getElementById('duration-slider').value;
        return `the ${km} needed for your ${minutes}-minute target`;
    }
    return `your ${km} target`;
}

// ── Map setup ───────────────────────────────────────────────────

function initMap() {
    map = L.map('explore-map').setView([39.83, -98.58], 5);
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        attribution: '&copy; OpenStreetMap contributors',
        maxZoom: 18,
    }).addTo(map);
    tileLayer = L.layerGroup().addTo(map);
    tileLayerSecondary = L.layerGroup().addTo(map);
    newTilesLayer = L.layerGroup().addTo(map);  // above coverage, below routes
    objectiveLayer = L.layerGroup().addTo(map);  // grow-mode target (#638, #639)
    // FeatureGroup, not LayerGroup — routeLayer.getBounds() (used to fit the
    // map after routes are generated) only exists on FeatureGroup in Leaflet
    // 1.9.4; LayerGroup lacks it despite otherwise sharing the same API.
    routeLayer = L.featureGroup().addTo(map);
    waypointMarkers = L.layerGroup().addTo(map);

    // On desktop the map flexes to fill its column, so its size also changes
    // when the route list below it grows or shrinks — not just on window resize.
    if (typeof ResizeObserver !== 'undefined') {
        new ResizeObserver(() => map.invalidateSize()).observe(document.getElementById('explore-map'));
    }

    // #491: target-area drawing. Only active while Rectangle or Polygon is
    // toggled on; otherwise these are no-ops and the map behaves as before
    // (pan/click-to-set-start).
    //
    // Rectangle: press and drag — pointer events (#674), so a finger draws
    // the box exactly like a mouse does. The old mousedown/move/up handlers
    // never fired for a touch drag, and with map dragging disabled the map
    // just sat there frozen.
    const container = map.getContainer();
    container.addEventListener('pointerdown', onRectPointerDown);
    container.addEventListener('pointermove', onRectPointerMove);
    container.addEventListener('pointerup', onRectPointerUp);
    container.addEventListener('pointercancel', onRectPointerCancel);
    map.on('mousemove', (e) => {
        if (drawAreaMode === 'polygon') updatePolygonPreview(e.latlng);
    });
    // Polygon: each click adds a corner; clicking the first corner,
    // double-clicking, or pressing Enter closes it.
    map.on('dblclick', (e) => {
        if (drawAreaMode !== 'polygon') return;
        L.DomEvent.stop(e);
        finishPolygon();
    });

    map.on('click', (e) => {
        // A mouse drag that drew a rectangle ends in a 'click' — swallow it
        // rather than dropping a start pin where the drag ended.
        if (Date.now() < _suppressMapClickUntil) { _suppressMapClickUntil = 0; return; }
        if (drawAreaMode === 'polygon') { addPolygonPoint(e.latlng); return; }
        if (isDrawingArea) return;
        clearHighlight();
        const routeType = document.getElementById('route-type-select').value;
        // In point-to-point mode: first click sets end if unset, else update start.
        if (routeType === 'point_to_point' && !endMarker) {
            setEnd(e.latlng.lat, e.latlng.lng);
        } else {
            setStart(e.latlng.lat, e.latlng.lng);
        }
    });

    // loadCoverage() fetches tiles for map.getBounds() as of the moment it's
    // called (setStart/setEnd/etc.) and never again — so panning or zooming
    // out afterward left the newly-visible viewport with no coverage tiles,
    // stuck showing whatever was fetched for the original view. Re-fetch on
    // every view change once a start point exists, same debounce as the
    // other triggers so a scroll-wheel zoom doesn't fire one request per tick.
    map.on('zoomend moveend', () => {
        if (startMarker) debouncedLoadCoverage();
    });

    // Own router (#645, #646): ?router_debug=<area> draws that routing area's
    // graph package (served by /api/router, or a local build in
    // static/router-debug/<area>/) over the map. Dev only: without the
    // parameter nothing is loaded.
    const routerDebugArea = new URLSearchParams(window.location.search).get('router_debug');
    if (routerDebugArea && /^[\w-]+$/.test(routerDebugArea)) loadRouterDebugLayer(routerDebugArea);
}

/** Load the router debug scripts on demand and attach the layer (#645). */
function loadRouterDebugLayer(area) {
    const load = (src) => new Promise((resolve, reject) => {
        const s = document.createElement('script');
        s.src = src;
        s.onload = resolve;
        s.onerror = () => reject(new Error(`failed to load ${src}`));
        document.head.appendChild(s);
    });
    load('/js/router/graph-format.js')
        .then(() => load('/js/router/router-debug-layer.js'))
        .then(() => window.RouterDebugLayer.attach(map, area))
        .catch((err) => console.error('[router debug]', err));
}

/** Enter area-draw mode `mode` ('rect' | 'polygon'), or leave it (null) (#491).
 *  Rectangle mode disables map panning so a press-drag draws a box instead
 *  of moving the map, and sets `touch-action: none` on the map so a finger
 *  drag reaches the pointer handlers instead of scrolling the page (Leaflet
 *  drops its own touch-action class along with dragging) (#674). Polygon
 *  mode keeps panning (corners are clicks) but turns off double-click zoom,
 *  since double-click closes the polygon. Leaving either mode (null) always
 *  restores dragging, double-click zoom and the default touch-action. */
function setDrawAreaMode(mode) {
    drawAreaMode = mode;
    isDrawingArea = mode !== null;
    if (mode !== 'rect') releaseRectPointer();
    document.getElementById('draw-area-btn').classList.toggle('active', mode === 'rect');
    document.getElementById('draw-polygon-btn').classList.toggle('active', mode === 'polygon');
    map.dragging[mode === 'rect' ? 'disable' : 'enable']();
    map.doubleClickZoom[mode === 'polygon' ? 'disable' : 'enable']();
    const container = map.getContainer();
    container.style.cursor = mode ? 'crosshair' : '';
    container.style.touchAction = mode === 'rect' ? 'none' : '';
    if (mode !== 'polygon') resetPolygonDraft();
    const status = document.getElementById('area-status');
    if (mode === 'rect') {
        status.textContent = 'Drag on the map to draw an area (Esc cancels)…';
    } else if (mode === 'polygon') {
        status.textContent = 'Click to add corners — click the first corner or double-click to finish (Esc cancels)…';
    } else {
        status.textContent = selectedArea ? 'Area selected — routes stay within it' : '';
    }
}

function toggleDrawArea(mode) {
    if (drawAreaMode === mode) {
        cancelAreaDrawing();
        return;
    }
    // Switching tools mid-draw drops the half-drawn shape.
    if (drawAreaMode) cancelAreaDrawing();
    setDrawAreaMode(mode);
}

/** Abandon an in-progress drawing, keeping any previously selected area. */
function cancelAreaDrawing() {
    if (drawAreaMode === 'rect' && _drawStartLatLng) {
        _drawStartLatLng = null;
        removeAreaLayer();
        restoreSelectedAreaLayer();
    }
    setDrawAreaMode(null);
}

// ── Rectangle drawing via pointer events (#674) ──────────────────

/** Let go of the pointer drawing the rectangle, if any. */
function releaseRectPointer() {
    if (_rectPointerId === null) return;
    const container = map.getContainer();
    try {
        if (container.hasPointerCapture && container.hasPointerCapture(_rectPointerId)) {
            container.releasePointerCapture(_rectPointerId);
        }
    } catch (_) { /* pointer already gone */ }
    _rectPointerId = null;
}

function onRectPointerDown(e) {
    if (drawAreaMode !== 'rect' || _rectPointerId !== null) return;
    if (!e.isPrimary || (e.pointerType === 'mouse' && e.button !== 0)) return;
    // Zoom buttons, attribution etc. keep working while in draw mode.
    if (e.target && e.target.closest && e.target.closest('.leaflet-control')) return;
    e.preventDefault();
    _rectPointerId = e.pointerId;
    try { map.getContainer().setPointerCapture(e.pointerId); } catch (_) { /* best effort */ }
    _drawStartLatLng = map.mouseEventToLatLng(e);
    removeAreaLayer();
    drawAreaLayer = L.rectangle(L.latLngBounds(_drawStartLatLng, _drawStartLatLng), AREA_STYLE).addTo(map);
}

function onRectPointerMove(e) {
    if (drawAreaMode !== 'rect' || e.pointerId !== _rectPointerId) return;
    if (!_drawStartLatLng || !drawAreaLayer) return;
    e.preventDefault();
    drawAreaLayer.setBounds(L.latLngBounds(_drawStartLatLng, map.mouseEventToLatLng(e)));
}

function onRectPointerUp(e) {
    if (drawAreaMode !== 'rect' || e.pointerId !== _rectPointerId) return;
    const start = _drawStartLatLng;
    _drawStartLatLng = null;
    // A mouse/pen drag is followed by a 'click' on the map; don't let it drop a pin.
    _suppressMapClickUntil = Date.now() + 500;
    try {
        const drawnBounds = start ? L.latLngBounds(start, map.mouseEventToLatLng(e)) : null;
        if (!drawnBounds || !drawnBounds.isValid()
            || drawnBounds.getNorthEast().equals(drawnBounds.getSouthWest())) {
            // Degenerate rectangle (no drag distance) — treat as a cancel.
            removeAreaLayer();
            restoreSelectedAreaLayer();
        } else {
            setSelectedArea([
                drawnBounds.getSouth(), drawnBounds.getWest(),
                drawnBounds.getNorth(), drawnBounds.getEast(),
            ]);
        }
    } finally {
        // Always leave draw mode — restores map dragging and touch-action
        // even if something above threw.
        setDrawAreaMode(null);
    }
}

/** The browser took the pointer (e.g. a system gesture): drop the half-drawn
 *  box but stay in rectangle mode so the rider can simply try again. */
function onRectPointerCancel(e) {
    if (e.pointerId !== _rectPointerId) return;
    _rectPointerId = null;
    if (_drawStartLatLng) {
        _drawStartLatLng = null;
        removeAreaLayer();
        restoreSelectedAreaLayer();
    }
}

function removeAreaLayer() {
    if (drawAreaLayer) { map.removeLayer(drawAreaLayer); drawAreaLayer = null; }
}

/** Redraw the selected area's shape (after a cancelled redraw removed it). */
function restoreSelectedAreaLayer() {
    if (!selectedArea || drawAreaLayer) return;
    drawAreaLayer = window.ExploreRefine.isPolygonArea(selectedArea)
        ? L.polygon(selectedArea, AREA_STYLE).addTo(map)
        : L.rectangle([[selectedArea[0], selectedArea[1]], [selectedArea[2], selectedArea[3]]], AREA_STYLE).addTo(map);
}

function setSelectedArea(area) {
    selectedArea = area;
    document.getElementById('clear-area-btn').classList.remove('d-none');
    document.getElementById('area-status').textContent = 'Area selected — routes stay within it';
    if (objectiveKind()) refreshObjectivePreview();
}

function clearArea() {
    if (isDrawingArea) setDrawAreaMode(null);
    removeAreaLayer();
    selectedArea = null;
    document.getElementById('clear-area-btn').classList.add('d-none');
    document.getElementById('area-status').textContent = '';
    if (objectiveKind()) refreshObjectivePreview();
}

// ── Polygon drawing ───────────────────────────────────────────────

function resetPolygonDraft() {
    _polyPts = [];
    if (_polyPreview) { map.removeLayer(_polyPreview); _polyPreview = null; }
    if (_polyVertices) { map.removeLayer(_polyVertices); _polyVertices = null; }
    // An unfinished polygon outline: drop it and put back the old area.
    if (drawAreaLayer && drawAreaLayer._isPolygonDraft) {
        removeAreaLayer();
        restoreSelectedAreaLayer();
    }
}

function addPolygonPoint(latlng) {
    if (_polyPts.length >= 3) {
        // Clicking (near) the first corner closes the polygon.
        const first = map.latLngToContainerPoint(_polyPts[0]);
        if (first.distanceTo(map.latLngToContainerPoint(latlng)) <= 12) {
            finishPolygon();
            return;
        }
    }
    // Ignore a repeat click on the last corner (the first half of a double-click).
    const last = _polyPts[_polyPts.length - 1];
    if (last && map.latLngToContainerPoint(last).distanceTo(map.latLngToContainerPoint(latlng)) <= 4) return;

    if (_polyPts.length === 0) {
        // First corner of a new polygon: the old area stays selected until
        // this one is finished, but its shape steps aside.
        removeAreaLayer();
        drawAreaLayer = L.polyline([], AREA_STYLE).addTo(map);
        drawAreaLayer._isPolygonDraft = true;
        _polyVertices = L.layerGroup().addTo(map);
    }
    _polyPts.push(latlng);
    drawAreaLayer.setLatLngs(_polyPts);
    const isFirst = _polyPts.length === 1;
    const vertex = L.circleMarker(latlng, {
        radius: isFirst ? 6 : 4, color: '#0B6FA6', weight: 2,
        fillColor: '#ffffff', fillOpacity: 1, bubblingMouseEvents: false,
    }).addTo(_polyVertices);
    if (isFirst) {
        vertex.bindTooltip('Click to finish', { direction: 'top' });
        vertex.on('click', (ev) => { L.DomEvent.stop(ev); finishPolygon(); });
    }

    const remaining = MAX_POLYGON_VERTICES - _polyPts.length;
    if (remaining <= 0) {
        finishPolygon();
    } else if (_polyPts.length >= 3) {
        document.getElementById('area-status').textContent =
            `${_polyPts.length} corners — click the first corner or double-click to finish (Esc cancels)`;
    }
}

function updatePolygonPreview(latlng) {
    if (!_polyPts.length) return;
    const pts = [_polyPts[_polyPts.length - 1], latlng];
    if (_polyPts.length >= 2) pts.push(_polyPts[0]);
    if (_polyPreview) {
        _polyPreview.setLatLngs(pts);
    } else {
        _polyPreview = L.polyline(pts, { ...AREA_STYLE, weight: 1, opacity: 0.6, interactive: false }).addTo(map);
    }
}

function finishPolygon() {
    const status = document.getElementById('area-status');
    if (_polyPts.length < 3) {
        status.textContent = 'A polygon needs at least 3 corners — keep clicking, or Esc to cancel';
        return;
    }
    const R = window.ExploreRefine;
    const poly = _polyPts.map(ll => [ll.lat, ll.lng]);
    if (R.polygonSelfIntersects(poly)) {
        status.textContent = 'The edges cross — draw the corners in order around the area. Try again.';
        resetPolygonDraft();
        return;
    }
    if (_polyPreview) { map.removeLayer(_polyPreview); _polyPreview = null; }
    if (_polyVertices) { map.removeLayer(_polyVertices); _polyVertices = null; }
    _polyPts = [];
    removeAreaLayer();
    drawAreaLayer = L.polygon(poly, AREA_STYLE).addTo(map);
    setSelectedArea(poly);
    setDrawAreaMode(null);
}

function setStart(lat, lon, label = null) {
    if (startMarker) map.removeLayer(startMarker);
    startMarker = L.marker([lat, lon], {
        title: 'Start',
        alt: 'Route start point',
    }).addTo(map).bindPopup('Start').openPopup();
    document.getElementById('start-display').textContent = label || `${lat.toFixed(4)}, ${lon.toFixed(4)}`;
    updateWorkflowState();
    // #488: coverage loads silently against the new start point instead of
    // requiring a separate "Load Coverage" step. Debounced so repositioning
    // the pin with a few quick clicks doesn't fire a fetch per click.
    debouncedLoadCoverage();
}

function setEnd(lat, lon, label = null) {
    if (endMarker) map.removeLayer(endMarker);
    // Coral/red end marker to distinguish from the default blue start marker.
    endMarker = L.marker([lat, lon], {
        title: 'End',
        alt: 'Route end point',
        icon: L.divIcon({
            className: '',
            html: '<svg xmlns="http://www.w3.org/2000/svg" width="25" height="41" viewBox="0 0 25 41">' +
                  '<path d="M12.5 0C5.6 0 0 5.6 0 12.5c0 9.4 12.5 28.5 12.5 28.5S25 21.9 25 12.5C25 5.6 19.4 0 12.5 0z" fill="#C4483A"/>' +
                  '<circle cx="12.5" cy="12.5" r="5" fill="#fff"/>' +
                  '</svg>',
            iconSize: [25, 41],
            iconAnchor: [12, 41],
            popupAnchor: [1, -34],
        }),
    }).addTo(map).bindPopup('End').openPopup();
    document.getElementById('end-display').textContent = label || `${lat.toFixed(4)}, ${lon.toFixed(4)}`;
    updateWorkflowState();
    // Reload coverage so a far-apart end point (point-to-point) picks up
    // corridor mode instead of leaving stale viewport-only coverage in place.
    // Debounced — see setStart().
    debouncedLoadCoverage();
}

function clearEnd() {
    if (endMarker) { map.removeLayer(endMarker); endMarker = null; }
    document.getElementById('end-display').textContent = 'Click map or search to set';
    document.getElementById('end-search-input').value = '';
    updateWorkflowState();
}

// ── Route type toggle ───────────────────────────────────────────

function onRouteTypeChange() {
    const isPtp = document.getElementById('route-type-select').value === 'point_to_point';
    document.getElementById('end-location-group').classList.toggle('d-none', !isPtp);
    if (!isPtp) clearEnd();
    updateWorkflowState();
    // Switching shape changes which branch of loadCoverage() applies (corridor
    // vs start+distance radius vs viewport) — reload so stale coverage from
    // the previous shape doesn't linger. Debounced — see setStart().
    if (startMarker) debouncedLoadCoverage();
}

// ── Workflow step tracking (#361) ──────────────────────────────

function isCoverageReady() {
    const mode = getCoverageMode();
    return !!coverageData && !(mode === 'both' && !coverageDataSecondary);
}

function updateWorkflowState() {
    const coverageReady = isCoverageReady();
    const startReady = !!startMarker;
    const isPtp = document.getElementById('route-type-select').value === 'point_to_point';
    const ready = coverageReady && startReady && (!isPtp || !!endMarker);

    document.getElementById('workflow-step-1').classList.toggle('workflow-step-done', startReady);
    document.getElementById('workflow-step-2').classList.toggle('workflow-step-done', ready);

    if (!explorationWorker) return; // unsupported-worker state already disables the button with its own message

    const btn = document.getElementById('generate-route-btn');
    // A coverage reload mid-run used to re-enable Generate, letting a second
    // run start while the first was still streaming results.
    btn.disabled = !ready || _generating;
    // Coral (.btn-cta) is reserved for this one enabled CTA on the page (#361).
    btn.classList.toggle('btn-cta', ready);
    btn.classList.toggle('btn-outline-primary', !ready);

    // Workout combo button requires coverage loaded (start not required — uses workout start).
    const comboBtn = document.getElementById('workout-combo-btn');
    if (comboBtn) comboBtn.disabled = !coverageReady || !explorationWorker || _generating;

    const statusEl = document.getElementById('worker-status');
    if (!ready) {
        const missing = [];
        if (!startReady) missing.push('set a start point');
        if (startReady && !coverageReady) missing.push('wait for coverage to finish loading');
        if (isPtp && !endMarker) missing.push('set an end point');
        statusEl.textContent = `Next: ${missing.join(' and ')} to generate routes.`;
        // #564 — a muted small line below a busy control panel is easy to
        // miss as the reason the button is disabled; bump its weight (no new
        // color) so it reads as anchored to the button just above it rather
        // than blending into the other small-muted text on the page.
        statusEl.classList.add('fw-medium');
    } else {
        statusEl.textContent = 'Ready to generate routes.';
        statusEl.classList.remove('fw-medium');
    }
}

// ── Location search (geocoding) ──────────────────────────────────

async function searchLocation() {
    const input = document.getElementById('location-search-input');
    const btn = document.getElementById('location-search-btn');
    const query = input.value.trim();
    if (!query) return;

    btn.disabled = true;
    const statusEl = document.getElementById('start-display');
    const previousText = statusEl.textContent;
    statusEl.textContent = 'Searching…';

    try {
        const result = await api.geocodeLocation(query);
        if (result.status !== 'success') {
            statusEl.textContent = previousText;
            if (typeof showToast === 'function') showToast(result.message || 'Location not found', 'warning');
            return;
        }
        map.setView([result.lat, result.lon], 12);
        setStart(result.lat, result.lon, result.display_name);
    } catch (e) {
        statusEl.textContent = previousText;
        if (typeof showToast === 'function') showToast(e.message || 'Location search failed', 'error');
    } finally {
        btn.disabled = false;
    }
}

async function searchEndLocation() {
    const input = document.getElementById('end-search-input');
    const btn = document.getElementById('end-search-btn');
    const query = input.value.trim();
    if (!query) return;

    btn.disabled = true;
    const statusEl = document.getElementById('end-display');
    const previousText = statusEl.textContent;
    statusEl.textContent = 'Searching…';

    try {
        const result = await api.geocodeLocation(query);
        if (result.status !== 'success') {
            statusEl.textContent = previousText;
            if (typeof showToast === 'function') showToast(result.message || 'Location not found', 'warning');
            return;
        }
        setEnd(result.lat, result.lon, result.display_name);
        map.setView([result.lat, result.lon], 12);
    } catch (e) {
        statusEl.textContent = previousText;
        if (typeof showToast === 'function') showToast(e.message || 'Location search failed', 'error');
    } finally {
        btn.disabled = false;
    }
}

async function useMyLocation() {
    const btn = document.getElementById('use-my-location-btn');
    if (!navigator.geolocation) {
        if (typeof showToast === 'function') showToast('Geolocation is not supported by this browser', 'warning');
        return;
    }

    btn.disabled = true;
    const statusEl = document.getElementById('start-display');
    const previousText = statusEl.textContent;
    statusEl.textContent = 'Locating…';

    navigator.geolocation.getCurrentPosition(
        (position) => {
            const { latitude, longitude } = position.coords;
            map.setView([latitude, longitude], 13);
            setStart(latitude, longitude);
            btn.disabled = false;
        },
        (err) => {
            statusEl.textContent = previousText;
            if (typeof showToast === 'function') showToast(geolocationErrorMessage(err), 'error');
            btn.disabled = false;
        },
        { enableHighAccuracy: false, timeout: 10000 },
    );
}

// Insecure origins never fire the browser's permission prompt at all —
// PERMISSION_DENIED fires immediately with an implementation-defined message
// that doesn't explain why (design review 2026-07-28, finding ERR-1; #526
// fixes the underlying insecure-origin problem via HTTPS, this covers
// devices/browsers that still hit it during rollout or on old bookmarks).
function geolocationErrorMessage(err) {
    const insecureOrigin = location.protocol !== 'https:' && location.hostname !== 'localhost';
    if (err.code === err.PERMISSION_DENIED) {
        if (insecureOrigin) {
            return 'Location requires a secure (https://) connection — this page was loaded over plain HTTP.';
        }
        return 'Location permission was denied. Check your browser\'s site settings to allow it.';
    }
    if (err.code === err.POSITION_UNAVAILABLE) {
        return 'Your location is currently unavailable. Try again in a moment.';
    }
    if (err.code === err.TIMEOUT) {
        return 'Timed out while determining your location. Try again.';
    }
    return err.message || 'Unable to determine your location';
}

// ── Web Worker ──────────────────────────────────────────────────

function initWorker() {
    if (typeof Worker === 'undefined') {
        document.getElementById('worker-status').textContent = 'Web Workers not supported — route generation unavailable';
        document.getElementById('generate-route-btn').disabled = true;
        return;
    }
    // Versioned so a deploy that changes the worker isn't masked by a
    // browser-cached copy of the old one.
    explorationWorker = new Worker('/js/exploration-worker.js?v=7');
}

// ── Coverage loading ────────────────────────────────────────────

function getCoverageMode() {
    return document.getElementById('coverage-type-select').value; // '14' | '17' | 'both'
}

function milesToDegLat(miles) {
    return miles / 69.0;
}

function milesToDegLon(miles, atLat) {
    return miles / (69.172 * Math.cos(atLat * Math.PI / 180));
}

/**
 * Split the straight line between two points into a chain of overlapping
 * boxes, each within maxSpanDeg per side (after padding) and padded by
 * bufferMiles — used when a point-to-point route's own start/end bbox is too
 * large for the coverage endpoints to accept in one request.
 *
 * #584: the split size fed into `segments` below is maxSpanDeg *minus* the
 * padding that gets added back to every box afterward — not the raw
 * maxSpanDeg. Splitting on the raw value and padding afterward let the
 * padding (meant to be a safety margin under the backend's hard
 * MAX_BBOX_DEGREES limit) get added on top of an already-maxSpanDeg-sized
 * box, pushing some boxes' final padded span past the backend limit and
 * causing an unretried 400 on long point-to-point routes.
 */
function computeCorridorBoxes(startLatLng, endLatLng, bufferMiles, maxSpanDeg) {
    const latSpan = Math.abs(endLatLng.lat - startLatLng.lat);
    const lonSpan = Math.abs(endLatLng.lng - startLatLng.lng);

    // Each box below is padded by bufferMiles on *both* edges of an axis
    // (e.g. south AND north), so the raw (pre-padding) split size must leave
    // room for 2x the padding on whichever axis pads wider. milesToDegLon
    // grows with |latitude| (cos shrinks toward the poles), so use the
    // higher-magnitude latitude of the two endpoints as the conservative
    // case — any point interpolated between them has |lat| no greater than
    // that, so its actual per-box longitude padding can only be smaller.
    const worstLat = Math.max(Math.abs(startLatLng.lat), Math.abs(endLatLng.lat));
    const padLatDeg = milesToDegLat(bufferMiles);
    const padLonDeg = milesToDegLon(bufferMiles, worstLat);
    const maxPadDeg = Math.max(padLatDeg, padLonDeg);
    // Floor guards against a degenerate/negative split size at extreme
    // latitudes where padding alone could approach or exceed maxSpanDeg —
    // not a realistic case for road rides, but keeps this from producing an
    // absurd segment count instead of just a wider-than-ideal box.
    const rawSplitDeg = Math.max(0.05, maxSpanDeg - 2 * maxPadDeg);

    const segments = Math.max(1, Math.ceil(Math.max(latSpan, lonSpan) / rawSplitDeg));

    const boxes = [];
    for (let i = 0; i < segments; i++) {
        const lat0 = startLatLng.lat + (endLatLng.lat - startLatLng.lat) * (i / segments);
        const lon0 = startLatLng.lng + (endLatLng.lng - startLatLng.lng) * (i / segments);
        const lat1 = startLatLng.lat + (endLatLng.lat - startLatLng.lat) * ((i + 1) / segments);
        const lon1 = startLatLng.lng + (endLatLng.lng - startLatLng.lng) * ((i + 1) / segments);

        const padLat = milesToDegLat(bufferMiles);
        const padLon = milesToDegLon(bufferMiles, (lat0 + lat1) / 2);
        boxes.push({
            south: Math.min(lat0, lat1) - padLat,
            north: Math.max(lat0, lat1) + padLat,
            west: Math.min(lon0, lon1) - padLon,
            east: Math.max(lon0, lon1) + padLon,
        });
    }
    return boxes;
}

/**
 * Tile a square region around `centerLatLng` (out to `radiusMiles`, padded by
 * `bufferMiles`) into a chain of overlapping boxes each within `maxSpanDeg` per
 * side — the loop/out-and-back equivalent of computeCorridorBoxes() above, but
 * for a point+radius area instead of a line between two points.
 *
 * `radiusMiles` is rounded up to the nearest RADIUS_ROUNDING_MILES first so
 * small target-distance changes that round to the same value produce the same
 * boxes and hit _corridorCoverageCache instead of missing on every debounced
 * reload. Returns `{ boxes, bounds, clamped }` — `bounds` is the outer
 * [south, west, north, east] rectangle the boxes tile (padded, post-clamp);
 * `clamped` is true if the true reach radius had to be shrunk to keep the grid
 * within MAX_RADIUS_GRID_DIM x MAX_RADIUS_GRID_DIM boxes.
 */
function computeRadiusBoxes(centerLatLng, radiusMiles, bufferMiles, maxSpanDeg) {
    const roundedRadiusMiles = Math.ceil(radiusMiles / RADIUS_ROUNDING_MILES) * RADIUS_ROUNDING_MILES;

    const padLatDeg = milesToDegLat(bufferMiles);
    const padLonDeg = milesToDegLon(bufferMiles, centerLatLng.lat);
    const maxPadDeg = Math.max(padLatDeg, padLonDeg);
    const rawSplitDeg = Math.max(0.05, maxSpanDeg - 2 * maxPadDeg);

    // How large an outer half-width (in degrees) MAX_RADIUS_GRID_DIM cells of
    // rawSplitDeg can cover, converted back to miles at this latitude — the
    // ceiling on the *effective* radius fed into the box grid.
    const maxOuterHalfDeg = (MAX_RADIUS_GRID_DIM * rawSplitDeg) / 2;
    const maxRadiusMilesLat = maxOuterHalfDeg * 69.0;
    const maxRadiusMilesLon = maxOuterHalfDeg * 69.172 * Math.cos(centerLatLng.lat * Math.PI / 180);
    const maxRadiusMiles = Math.min(maxRadiusMilesLat, maxRadiusMilesLon);

    const clamped = roundedRadiusMiles > maxRadiusMiles;
    const effectiveRadiusMiles = clamped ? maxRadiusMiles : roundedRadiusMiles;

    const outerPadLatDeg = milesToDegLat(effectiveRadiusMiles) + padLatDeg;
    const outerPadLonDeg = milesToDegLon(effectiveRadiusMiles, centerLatLng.lat) + padLonDeg;
    const outer = {
        south: centerLatLng.lat - outerPadLatDeg,
        north: centerLatLng.lat + outerPadLatDeg,
        west: centerLatLng.lng - outerPadLonDeg,
        east: centerLatLng.lng + outerPadLonDeg,
    };
    const bounds = [outer.south, outer.west, outer.north, outer.east];

    if ((outer.north - outer.south) <= maxSpanDeg && (outer.east - outer.west) <= maxSpanDeg) {
        return { boxes: [outer], bounds, clamped };
    }

    const cols = Math.max(1, Math.min(MAX_RADIUS_GRID_DIM, Math.ceil((outer.east - outer.west) / rawSplitDeg)));
    const rows = Math.max(1, Math.min(MAX_RADIUS_GRID_DIM, Math.ceil((outer.north - outer.south) / rawSplitDeg)));

    const boxes = [];
    for (let r = 0; r < rows; r++) {
        const south0 = outer.south + (outer.north - outer.south) * (r / rows);
        const north0 = outer.south + (outer.north - outer.south) * ((r + 1) / rows);
        const rowPadLon = milesToDegLon(bufferMiles, (south0 + north0) / 2);
        for (let c = 0; c < cols; c++) {
            const west0 = outer.west + (outer.east - outer.west) * (c / cols);
            const east0 = outer.west + (outer.east - outer.west) * ((c + 1) / cols);
            boxes.push({
                south: south0 - padLatDeg,
                north: north0 + padLatDeg,
                west: west0 - rowPadLon,
                east: east0 + rowPadLon,
            });
        }
    }
    return { boxes, bounds, clamped };
}

/** Slippy-map (Web Mercator) tile index for (lat, lon) at `zoom` — ported from
 *  src/coverage_tracker.py's lat_lon_to_tile() so total-tile counts computed
 *  here match the server's exactly. */
function latLonToTile(lat, lon, zoom) {
    const n = Math.pow(2, zoom);
    const x = Math.floor((lon + 180.0) / 360.0 * n);
    const latRad = lat * Math.PI / 180;
    const y = Math.floor((1.0 - Math.asinh(Math.tan(latRad)) / Math.PI) / 2.0 * n);
    return [x, y];
}

/** Total tile count within [south, west, north, east] at `zoom`, matching
 *  coverage_tracker.py:638's (max_tx-min_tx+1)*(max_ty-min_ty+1) — computed
 *  directly from the rectangle rather than summed per sub-box, so it's exact
 *  regardless of how many overlapping boxes the bounds were tiled into. */
function tileCountInBounds(bounds, zoom) {
    const [south, west, north, east] = bounds;
    const [minTx, minTy] = latLonToTile(north, west, zoom); // north = smaller y
    const [maxTx, maxTy] = latLonToTile(south, east, zoom); // south = larger y
    return (maxTx - minTx + 1) * (maxTy - minTy + 1);
}

/** Merge per-box tile-coverage responses into one result covering the full
 *  corridor/area. `bounds` is the enclosing rectangle (padded by the corridor/
 *  radius buffer) — the route-generation worker needs a real bounds to
 *  enumerate candidate tiles against, same as the single-bbox path. */
function mergeCoverageResults(results, bounds) {
    const successes = results.filter(r => r && r.status === 'success');
    if (successes.length === 0) {
        return results.find(r => r) || { status: 'error', message: 'Failed to load coverage' };
    }

    const visited = {};
    for (const r of successes) Object.assign(visited, r.visited);
    // Computed analytically from the merged outer bounds rather than summed
    // per-box — summing double-counts tiles in the deliberate overlap between
    // adjacent padded boxes, which under-reports coverage_pct (worse as box
    // count grows, e.g. the loop/out-and-back radius grid).
    const totalInBounds = tileCountInBounds(bounds, successes[0].zoom);

    return {
        status: 'success',
        visited,
        total_in_bounds: totalInBounds,
        visited_count: Object.keys(visited).length,
        coverage_pct: totalInBounds > 0 ? Math.round((Object.keys(visited).length / totalInBounds) * 1000) / 10 : 0,
        bounds,
        computed_at: new Date().toISOString(),
        zoom: successes[0].zoom,
        // #563 — best-effort passthrough of a stale-data flag from the
        // backend's stale-serving fast path, if any box's response carried
        // one. Checked generically (see the isStale() helper below) since
        // the exact field name the backend agent landed wasn't available
        // when this was written.
        stale: successes.some(r => isStale(r)),
        // Yard/übersquadrat are full-history (#637), so every box names the
        // same version of them. Pass the first through unchanged.
        achievements_version: (successes.find(r => r.achievements_version) || {}).achievements_version,
    };
}

/**
 * #563 — the backend is separately adding a stale-serving fast path to the
 * coverage endpoint (so a slow full rebuild doesn't block the response),
 * expected to flag a stale-but-immediate response somehow — e.g. a field
 * like `stale: true` or `is_stale: true` (the latter is the existing
 * convention in app/services/weather_service.py's own stale-fallback path).
 * Written defensively against either name (or neither, if the backend used
 * something else entirely) so this never hard-depends on one exact shape.
 */
function isStale(result) {
    return !!(result && (result.stale || result.is_stale));
}

/**
 * #567: previously this always returned {status: 'success', roadless: []}
 * even when *every* per-segment roadless (water-exclusion) lookup failed —
 * there was no way for the caller to tell "no water in this corridor" apart
 * from "the Overpass lookup failed for some/all segments." Now carries a
 * failedCount/totalCount alongside the merged runs so the caller can warn
 * on a genuine failure instead of staying silent.
 *
 * `results` are roadless-tiles responses for chunks of `boxCounts[i]` boxes
 * each (#604 — one request per chunk, not per box). A response's own
 * `failed_boxes` counts boxes the backend couldn't look up; a request that
 * failed outright counts all of its boxes. Runs ([y, x0, x1]) from
 * different chunks may overlap — the worker's lookup tolerates that.
 */
function mergeRoadlessResults(results, boxCounts) {
    const runs = [];
    let failedCount = 0;
    results.forEach((r, i) => {
        if (!r || r.status !== 'success') { failedCount += boxCounts[i]; return; }
        failedCount += r.failed_boxes || 0;
        for (const run of r.roadless_runs || []) runs.push(run);
    });
    const totalCount = boxCounts.reduce((a, b) => a + b, 0);
    return { status: 'success', roadless_runs: runs, failedCount, totalCount };
}

/** Fetch roadless (water) tiles for a whole box set at `zoom` — chunked to
 *  ROADLESS_MAX_BOXES_PER_REQUEST boxes per request and cached as a set. */
function fetchRoadlessBoxes(boxes, zoom) {
    const key = `${zoom}:` + boxes.map(b => `${b.south.toFixed(4)},${b.west.toFixed(4)},${b.north.toFixed(4)},${b.east.toFixed(4)}`).join(';');
    const cached = _corridorRoadlessCache.get(key);
    if (cached) return Promise.resolve(cached);
    const chunks = [];
    for (let i = 0; i < boxes.length; i += ROADLESS_MAX_BOXES_PER_REQUEST) {
        chunks.push(boxes.slice(i, i + ROADLESS_MAX_BOXES_PER_REQUEST));
    }
    return Promise.all(chunks.map(chunk => api.getRoadlessTiles(chunk, zoom).catch(() => null)))
        .then(results => {
            const merged = mergeRoadlessResults(results, chunks.map(c => c.length));
            if (merged.failedCount === 0) _corridorRoadlessCache.set(key, merged);
            return merged;
        });
}

/**
 * #567: did a fetchRoadless() result represent a genuine lookup failure, as
 * opposed to "no water found" (success) or an intentional skip (no bounds
 * to query, e.g. a full-history load at map zoom < 10)? Handles both the
 * merged shape (mergeRoadlessResults, above — a failedCount) and the
 * single-bbox shape (a plain {status: 'success' | 'error' | 'skipped'}
 * response from fetchOne's fetchRoadless below).
 */
function roadlessLookupFailed(result) {
    if (!result) return false; // shouldn't happen post-#567, but never false-alarm on it
    if (typeof result.failedCount === 'number') return result.failedCount > 0;
    if (result.status === 'success') return (result.failed_boxes || 0) > 0;
    return result.status === 'error';
}

/** Clamp an oversized bbox to maxSpanDeg per side, keeping it centered on
 *  the input box's center — the map viewport itself has no size limit (a
 *  zoomed-out view on a wide screen can exceed COVERAGE_MAX_BBOX_DEGREES
 *  even when the start/end pins are close together and never trigger
 *  corridor mode), so this guards the non-corridor coverage fetch below
 *  from the same backend "bounding box too large" rejection (#595). */
function clampBoxSpan(south, west, north, east, maxSpanDeg) {
    const latSpan = north - south;
    const lonSpan = east - west;
    if (latSpan <= maxSpanDeg && lonSpan <= maxSpanDeg) {
        return { south, west, north, east };
    }
    const centerLat = (south + north) / 2;
    const centerLon = (west + east) / 2;
    const halfLat = Math.min(latSpan, maxSpanDeg) / 2;
    const halfLon = Math.min(lonSpan, maxSpanDeg) / 2;
    return {
        south: centerLat - halfLat,
        north: centerLat + halfLat,
        west: centerLon - halfLon,
        east: centerLon + halfLon,
    };
}

/** Returns a cached corridor-box result if this exact (rounded) box+zoom was
 *  already fetched this session, else fetches it and caches the result. */
function fetchCorridorBox(cache, fetchFn, box, zoom) {
    const key = `${zoom}:${box.south.toFixed(4)},${box.west.toFixed(4)},${box.north.toFixed(4)},${box.east.toFixed(4)}`;
    const cached = cache.get(key);
    if (cached) return Promise.resolve(cached);
    return fetchFn(box, zoom).then(result => {
        if (result && result.status === 'success') cache.set(key, result);
        return result;
    });
}

const debouncedLoadCoverage = window.debounce(() => { loadCoverage(); }, 400);

// ── #568: last-known-good routes cache (offline / dropped-connection fallback) ──
//
// Aside from an in-session in-memory corridor cache, Explore had no
// persisted last-known-good result — a dropped connection mid-ride meant
// starting from zero. Scoped to the routes result only (not coverage tiles):
// a full-history coverage payload is multi-MB even after #579's tile-render
// fix and risks blowing the ~5MB localStorage quota, whereas a routes result
// (a handful of directions' waypoint lists) is small and arguably more
// useful cached anyway — it's exactly what a rider needs to keep riding.

const LAST_ROUTES_CACHE_KEY = 'explore.lastRoutesCache.v1';

/** Best-effort localStorage write — a private window or blocked/full
 *  storage must degrade silently, never throw and break the calling flow. */
function saveLastRoutesCache(data) {
    try {
        localStorage.setItem(LAST_ROUTES_CACHE_KEY, JSON.stringify(data));
    } catch (_) { /* private window, quota exceeded, or storage blocked — ignore */ }
}

/** Best-effort localStorage read — same degrade-silently contract as
 *  saveLastRoutesCache(); a corrupt/foreign value just reads back as null. */
function loadLastRoutesCache() {
    try {
        const raw = localStorage.getItem(LAST_ROUTES_CACHE_KEY);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        return (parsed && Array.isArray(parsed.routes) && parsed.routes.length > 0) ? parsed : null;
    } catch (_) {
        return null;
    }
}

function formatCacheAge(savedAt) {
    const ms = Date.now() - (savedAt || 0);
    if (!(ms >= 0)) return 'recently';
    const hours = ms / 3600000;
    if (hours < 1) return `${Math.max(1, Math.round(ms / 60000))}m ago`;
    if (hours < 48) return `${Math.round(hours)}h ago`;
    return `${Math.round(hours / 24)}d ago`;
}

/**
 * Append a "Show last routes (cached Xh ago)" action into an already-shown
 * error/status container, when a previously-cached routes result exists —
 * an actionable alternative to a bare error state (#568). Appends rather
 * than replacing the container's content, so it composes with whatever
 * error markup (e.g. showCoverageError()'s renderErrorStateInto alert, or a
 * plain textContent status line) is already there.
 */
function offerCachedRoutesFallback(container) {
    if (!container) return;
    const cache = loadLastRoutesCache();
    if (!cache) return;

    const wrap = document.createElement('div');
    wrap.className = 'mt-2';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn btn-outline-secondary btn-sm';
    btn.innerHTML = `<i class="bi bi-clock-history me-1" aria-hidden="true"></i>Show last routes (cached ${formatCacheAge(cache.savedAt)})`;
    btn.addEventListener('click', () => renderCachedRoutes(cache));
    wrap.appendChild(btn);
    container.appendChild(wrap);
}

/**
 * Redraw a previously cached routes result (#568) onto the map — the
 * offline/last-known-good fallback offered by offerCachedRoutesFallback().
 * Only ever draws the lightweight Phase-1 (straight-line preview) data that
 * was cached: Phase-2 road-routing/verification both require a live network
 * call, so those stay available via each badge's own "Plot road route"
 * button for if/when connectivity returns, rather than being attempted here.
 */
function renderCachedRoutes(cache) {
    if (!cache || !cache.routes || cache.routes.length === 0) return;

    // Restore the pin(s) the cached result was generated against, if they've
    // since moved or were never set this session (e.g. a fresh page load) —
    // renderRoute() below computes each route's polyline from the *current*
    // startMarker/endMarker position, so a mismatch would draw the cached
    // waypoints from the wrong origin.
    if (cache.start && (!startMarker || startMarker.getLatLng().lat !== cache.start.lat || startMarker.getLatLng().lng !== cache.start.lon)) {
        setStart(cache.start.lat, cache.start.lon);
    }
    if (cache.uiShape) {
        document.getElementById('route-type-select').value = cache.uiShape;
        onRouteTypeChange();
    }
    if (cache.uiShape === 'point_to_point' && cache.end &&
        (!endMarker || endMarker.getLatLng().lat !== cache.end.lat || endMarker.getLatLng().lng !== cache.end.lon)) {
        setEnd(cache.end.lat, cache.end.lon);
    }

    clearHighlight();
    waypointMarkers.clearLayers();
    newTilesLayer.clearLayers();
    routeLayer.clearLayers();
    document.getElementById('route-list').innerHTML = '';
    _phase1Candidates = {};
    Object.keys(_phase1Polylines).forEach(k => delete _phase1Polylines[k]);
    Object.keys(_phase2Polylines).forEach(k => delete _phase2Polylines[k]);
    Object.keys(_newTileRectsByDirection).forEach(k => delete _newTileRectsByDirection[k]);

    cache.routes.forEach((route, i) => {
        renderRoute(route, i);
        addRouteListItem(route, i, cache.distanceKm, '· Cached');
        if (route.newTilesByZoom) renderNewTiles(route.newTilesByZoom, route.direction, 'candidate');
    });

    if (routeLayer.getBounds().isValid()) map.fitBounds(routeLayer.getBounds(), { padding: [40, 40] });

    const statusEl = document.getElementById('worker-status');
    if (statusEl) {
        statusEl.textContent = `Showing ${cache.routes.length} cached route${cache.routes.length > 1 ? 's' : ''} from ${formatCacheAge(cache.savedAt)} — reconnect and regenerate for fresh coverage.`;
    }
    updateWorkflowState();
}

/**
 * #564 — surface a coverage-load failure both as a toast (so it's noticed
 * even if the rider isn't looking at the sidebar) and as a persistent
 * in-place error with a Retry button (so recovering doesn't require
 * guessing that repositioning a pin or reopening the page re-triggers the
 * load). Reuses the app-wide renderErrorStateInto()/showToast() helpers
 * (common.js) that every other error path in this codebase already uses,
 * rather than inventing a one-off status treatment.
 */
function showCoverageError(message) {
    const statusEl = document.getElementById('coverage-status');
    const safeMessage = message || 'Failed to load coverage';
    if (typeof window.renderErrorStateInto === 'function') {
        window.renderErrorStateInto(statusEl, safeMessage, {
            variant: 'danger',
            small: true,
            retry: () => loadCoverage(),
        });
    } else {
        statusEl.textContent = `Error: ${safeMessage}`;
    }
    if (typeof showToast === 'function') showToast(safeMessage, 'error');
    // #568 — a coverage load failure (e.g. a dropped connection) leaves the
    // rider with no fresh coverage to generate against; offer whatever
    // routes were last successfully generated as an actionable fallback.
    offerCachedRoutesFallback(statusEl);
}

/**
 * #567 — the roadless (open-water) tile exclusion is best-effort by design
 * (a full-history load has no bounds to query, and the Overpass lookup can
 * fail) so it must never block coverage from loading. But failing silently
 * meant a suggested route could target open water with no visible
 * explanation. Mirrors showCoverageError()'s toast + persistent in-place
 * note pattern (#564), but writes into its own element rather than
 * #coverage-status — that line already carries the "Updated…" text, the
 * stale-data suffix (#563), and the retry counter, and this is a soft
 * degrade (coverage itself still loaded fine), not a replacement for any
 * of those.
 */
function showRoadlessWarning(message = 'Water exclusion unavailable — some suggested tiles may be unreachable') {
    const el = document.getElementById('roadless-warning');
    if (!el) {
        if (typeof showToast === 'function') showToast(message, 'warning');
        return;
    }
    if (typeof window.renderErrorStateInto === 'function') {
        window.renderErrorStateInto(el, message, { variant: 'warning', small: true });
    } else {
        el.textContent = message;
    }
    el.classList.remove('d-none');
    if (typeof showToast === 'function') showToast(message, 'warning');
}

function clearRoadlessWarning() {
    const el = document.getElementById('roadless-warning');
    if (!el) return;
    el.innerHTML = '';
    el.classList.add('d-none');
}

/**
 * #604 — Generate used to run straight away even while the water lookup was
 * still in flight, so routes got scored without water exclusion and the
 * "unavailable" warning only surfaced ~45 s later, over routes already on
 * screen. Wait up to ROADLESS_WAIT_MS for it; if it still hasn't landed,
 * say so *before* generating rather than after.
 */
async function awaitRoadlessData(statusEl) {
    const pending = _roadlessPending;
    if (!pending) return;
    statusEl.textContent = 'Waiting for water data…';
    let timer;
    const timedOut = await Promise.race([
        pending.then(() => false),
        new Promise(resolve => { timer = setTimeout(() => resolve(true), ROADLESS_WAIT_MS); }),
    ]);
    clearTimeout(timer);
    if (timedOut && _roadlessPending === pending) {
        showRoadlessWarning('Water data still loading — generating without water exclusion, so some suggested tiles may be unreachable');
    }
}

async function loadCoverage() {
    const callSeq = ++_coverageCallSeq;
    const statusEl = document.getElementById('coverage-status');
    const prevStatusText = statusEl.textContent;
    statusEl.textContent = 'Loading coverage…';

    const mode = getCoverageMode();
    const zooms = mode === 'both' ? [14, 17] : [parseInt(mode, 10)];

    // A point-to-point route whose own start/end span exceeds what the
    // coverage endpoints accept in one bbox gets a chain of corridor boxes
    // along the direct path instead — independent of the current map
    // viewport, since the pins may not even both be on-screen.
    const isPtp = document.getElementById('route-type-select').value === 'point_to_point';
    let corridorBoxes = null;
    let corridorBounds = null;
    let radiusClamped = false;
    if (isPtp && startMarker && endMarker) {
        const start = startMarker.getLatLng();
        const end = endMarker.getLatLng();
        const latSpan = Math.abs(end.lat - start.lat);
        const lonSpan = Math.abs(end.lng - start.lng);
        if (latSpan > COVERAGE_MAX_BBOX_DEGREES || lonSpan > COVERAGE_MAX_BBOX_DEGREES) {
            corridorBoxes = computeCorridorBoxes(start, end, CORRIDOR_BUFFER_MILES, COVERAGE_MAX_BBOX_DEGREES);
            const padLat = milesToDegLat(CORRIDOR_BUFFER_MILES);
            const padLon = milesToDegLon(CORRIDOR_BUFFER_MILES, (start.lat + end.lat) / 2);
            corridorBounds = [
                Math.min(start.lat, end.lat) - padLat,
                Math.min(start.lng, end.lng) - padLon,
                Math.max(start.lat, end.lat) + padLat,
                Math.max(start.lng, end.lng) + padLon,
            ];
        }
    } else if (!isPtp && startMarker) {
        // Loop/out-and-back coverage is derived from the start point and target
        // distance, not the map viewport — a rider planning a long ride
        // shouldn't have to zoom out far enough to see the whole route just to
        // get coverage data, and the viewport is an arbitrary basis for what
        // the route generator will actually search anyway.
        const distanceKm = await resolveTargetDistanceKm();
        if (callSeq !== _coverageCallSeq) return; // a newer call has taken over
        // Matches exploration-worker.js's own round-trip reachRadius formula
        // (reachBasisKm / 4) exactly, so the fetched area always matches what
        // the route generator will search.
        const reachRadiusMiles = (distanceKm / 4) / 1.60934;
        const { boxes, bounds, clamped } = computeRadiusBoxes(
            startMarker.getLatLng(), reachRadiusMiles, CORRIDOR_BUFFER_MILES, COVERAGE_MAX_BBOX_DEGREES
        );
        corridorBoxes = boxes;
        corridorBounds = bounds;
        radiusClamped = clamped;
    }

    // What this coverage depends on. The viewport only matters when there are
    // no corridor boxes; a pure pan/zoom in that case still re-fetches, but
    // keeps the route highlights since start/end/mode didn't change.
    const coverageKey = JSON.stringify([
        zooms, isPtp,
        startMarker ? [startMarker.getLatLng().lat, startMarker.getLatLng().lng] : null,
        endMarker ? [endMarker.getLatLng().lat, endMarker.getLatLng().lng] : null,
        corridorBoxes || 'viewport',
    ]);
    if (corridorBoxes && coverageKey === _renderedCoverageKey && !_coverageLoading && isCoverageReady()) {
        statusEl.textContent = prevStatusText; // nothing changed: keep what's rendered
        return;
    }

    const requestId = ++_coverageRequestId;
    _coverageLoading = true;
    _roadlessPending = null;
    clearRoadlessWarning();

    // #566 — once a retry is underway, "Retrying coverage load… (n/3)" is a
    // more specific, more useful signal than the generic slow-load hint
    // below, so the hint must not clobber it if it fires afterward (a
    // request that's already on its 2nd/3rd attempt by 5s is exactly the
    // case the hint is least helpful for). The reverse direction needs no
    // guard: onCoverageRetry always overwrites unconditionally, which is
    // correct — a retry starting after the hint has shown should replace it.
    let retryInProgress = false;

    const slowHintTimer = setTimeout(() => {
        if (requestId !== _coverageRequestId) return; // superseded by a newer request
        if (retryInProgress) return; // don't stomp the more specific retry counter (#566)
        statusEl.textContent = 'Still loading — first coverage load over your full ride history can take up to a minute…';
    }, 5000);

    // #563 — getTileCoverage()'s per-attempt timeout was cut from 45s to
    // ~12s now that the backend has a stale-serving fast path, but a
    // request can still time out and retry (e.g. a cold, never-before-built
    // tile index). Surface each retry attempt here instead of leaving
    // "Loading coverage…" as one static string for the whole stacked
    // duration. Deliberately generic — this only counts attempts via
    // api-client.js's onRetry hook, it doesn't depend on any particular
    // response field.
    const onCoverageRetry = (attemptNum, maxAttempts) => {
        if (requestId !== _coverageRequestId) return; // superseded by a newer request
        retryInProgress = true;
        statusEl.textContent = `Retrying coverage load… (${attemptNum}/${maxAttempts})`;
    };

    let fetchOne, fetchRoadless;
    if (corridorBoxes) {
        fetchOne = (tileZoom) => Promise.all(
            corridorBoxes.map(box => fetchCorridorBox(
                _corridorCoverageCache,
                (b, z) => api.getTileCoverage(b, z, onCoverageRetry),
                box, tileZoom
            ))
        ).then(results => mergeCoverageResults(results, corridorBounds));
        // #525: roadless tiles (open water) excluded from "new tile" targeting;
        // best-effort, same as the single-bbox path below. #604: every box
        // goes out in one request instead of one request per box.
        fetchRoadless = (tileZoom) => fetchRoadlessBoxes(corridorBoxes, tileZoom);
    } else {
        const bounds = map.getBounds();
        const mapZoom = map.getZoom();
        // The viewport itself has no size limit — a zoomed-out view on a wide
        // screen can exceed COVERAGE_MAX_BBOX_DEGREES even when the start/end
        // pins are close together and never trigger corridor mode above, so
        // clamp it the same way a corridor box is bounded (#595).
        const clampedBounds = clampBoxSpan(
            bounds.getSouth(), bounds.getWest(), bounds.getNorth(), bounds.getEast(),
            COVERAGE_MAX_BBOX_DEGREES,
        );

        fetchOne = (tileZoom) => mapZoom >= 10
            ? api.getTileCoverage(clampedBounds, tileZoom, onCoverageRetry)
            : api.getTileCoverage(null, tileZoom, onCoverageRetry);

        // #525: roadless tiles (open water, e.g. lakes) get excluded from
        // "new tile" targeting so routes stop chasing coverage credit in places
        // a rider can't actually go. Best-effort only — a full-history load has
        // no bounds to query against, and the Overpass lookup can fail, so
        // failures here just mean no exclusion rather than blocking coverage
        // entirely.
        // #567: the two null-producing cases above (no bounds vs. a genuine
        // fetch failure) used to be indistinguishable, which is exactly what
        // made the failure silent. Tag them explicitly so loadCoverage() can
        // warn on 'error' without also warning on the intentional 'skipped'
        // case (no bounds is not a failure).
        fetchRoadless = (tileZoom) => mapZoom >= 10
            ? api.getRoadlessTiles(clampedBounds, tileZoom).catch((e) => ({ status: 'error', message: (e && e.message) || 'Water-exclusion lookup failed' }))
            : Promise.resolve({ status: 'skipped' });
    }

    try {
        const results = await Promise.all(zooms.map(fetchOne));
        if (requestId !== _coverageRequestId) return; // a newer loadCoverage() call has since taken over

        const failed = results.find(d => d.status !== 'success');
        if (failed) {
            showCoverageError(failed.message);
            return;
        }

        coverageData = results[0];
        coverageDataSecondary = results[1] || null;
        _coverageIsCorridor = !!corridorBoxes;

        // Render as soon as coverage itself is ready — tile rendering never
        // reads .roadless_runs (only later route-generation scoring does, via
        // exploration-worker.js, which already tolerates it being absent).
        // Coverage is normally served from a warm in-memory index in tens
        // of milliseconds; roadless is a live Overpass lookup on any cache
        // miss, and often the slower/less reliable of the two (#600) — a
        // rider shouldn't wait on that just to see coverage that was
        // already sitting there ready. Clear any stale "new tile" highlight
        // from a previous start point/grid first (#488 had dropped this
        // rendering step entirely) — but only when the inputs changed, not
        // on a pan/zoom, or the current routes' highlights would vanish.
        if (coverageKey !== _renderedCoverageKey) newTilesLayer.clearLayers();
        renderTiles(coverageData, coverageDataSecondary);
        syncAchievements();
        if (objectiveKind()) refreshObjectivePreview();
        _renderedCoverageKey = coverageKey;
        // #582: the backend now always emits an explicit UTC offset
        // (datetime.now(timezone.utc).isoformat() -> "...+00:00", since the
        // deprecated datetime.utcnow() calls were replaced), and the
        // corridor-merge path's own synthetic timestamp (new Date().toISOString())
        // already ends in "Z" — both are directly parseable, so the manual
        // "+ 'Z'" this used to need for a bare naive-datetime string would now
        // produce an invalid double-offset string ("...+00:00Z") instead.
        const updatedAt = new Date(coverageData.computed_at);
        // #563 — flag when the backend's stale-serving fast path answered
        // with cached-but-possibly-outdated data rather than a fresh
        // rebuild, so a rider isn't silently planning against numbers that
        // don't yet reflect a just-synced activity.
        const staleSuffix = isStale(coverageData) || (coverageDataSecondary && isStale(coverageDataSecondary))
            ? ' (showing cached data — may not include your latest activity yet)'
            : '';
        const clampedSuffix = radiusClamped
            ? ' — coverage area capped for very long routes; tile targeting may be less precise near the far end'
            : '';
        statusEl.textContent = (corridorBoxes
            ? `Updated ${updatedAt.toLocaleTimeString()} (${isPtp ? 'corridor' : 'area'}: ${corridorBoxes.length} segment${corridorBoxes.length > 1 ? 's' : ''})`
            : `Updated ${updatedAt.toLocaleTimeString()}`) + staleSuffix + clampedSuffix;
        clearTimeout(slowHintTimer);
        updateWorkflowState();

        // Roadless (water-exclusion) data trails independently, attached
        // whenever it resolves — not awaited before the render above, but
        // Generate waits briefly on _roadlessPending (#604).
        const pending = Promise.all(zooms.map(fetchRoadless)).then((roadlessResults) => {
            if (requestId !== _coverageRequestId) return; // a newer loadCoverage() call has since taken over
            if (_roadlessPending === pending) _roadlessPending = null;
            coverageData.roadless_runs = (roadlessResults[0] && roadlessResults[0].status === 'success')
                ? roadlessResults[0].roadless_runs
                : [];
            if (coverageDataSecondary) {
                coverageDataSecondary.roadless_runs = (roadlessResults[1] && roadlessResults[1].status === 'success')
                    ? roadlessResults[1].roadless_runs
                    : [];
            }
            // #567 — surface a genuine roadless (water-exclusion) lookup
            // failure instead of the previous silent degrade: a route
            // generated without it can target open water with nothing
            // telling the rider why. Not triggered by "no water found" (a
            // real success with an empty list) or by the intentional
            // no-bounds skip on a full-history load.
            if (roadlessResults.some(roadlessLookupFailed)) {
                // A slow area's water now downloads in the background on the
                // server — say so, since a reload shortly will pick it up.
                const downloading = roadlessResults.some(r => r && /downloading/i.test(r.message || ''));
                showRoadlessWarning(downloading
                    ? 'Water data for this area is downloading — reload in a minute or two for water exclusion'
                    : undefined);
            } else {
                clearRoadlessWarning();
            }
            // Water rules out squares and yard gains (#638, #639).
            if (objectiveKind()) refreshObjectivePreview();
        }).catch(() => {}); // fetchOne/fetchRoadless already catch their own errors into a status object; this is just a backstop.
        _roadlessPending = pending;
    } catch (e) {
        if (requestId === _coverageRequestId) showCoverageError(e.message);
    } finally {
        clearTimeout(slowHintTimer);
        if (requestId === _coverageRequestId) {
            _coverageLoading = false;
            updateWorkflowState();
        }
    }
}

/** Fetch the yard/übersquadrat if the coverage just loaded names a version
 *  we don't have, then redraw and refresh the stats line (#637). Runs after
 *  the tiles are already on screen, so it never delays them. */
function syncAchievements() {
    const results = [coverageData, coverageDataSecondary].filter(Boolean);
    const zooms = results.map(c => c.zoom || 14);
    const statsEl = document.getElementById('achievements-stats');
    window.ExploreAchievements.renderStats(statsEl, zooms);
    window.ExploreAchievements.sync(results, api).then((changed) => {
        if (!changed || !coverageData) return;
        renderTiles(coverageData, coverageDataSecondary);
        window.ExploreAchievements.renderStats(statsEl,
            [coverageData, coverageDataSecondary].filter(Boolean).map(c => c.zoom || 14));
    });
}

/** "Show yard" / "Show übersquadrat" legend checkboxes (#637). */
function initAchievementToggles() {
    for (const [id, kind] of [['toggle-yard', 'yard'], ['toggle-ubersquadrat', 'uber']]) {
        const box = document.getElementById(id);
        if (!box) continue;
        box.checked = window.ExploreAchievements.isShown(kind);
        box.addEventListener('change', () => {
            window.ExploreAchievements.setShow(kind, box.checked);
            if (coverageData) renderTiles(coverageData, coverageDataSecondary);
        });
    }
}

// ── Grow übersquadrat / Grow yard (#638, #639) ─────────────────
//
// What to target is decided by the planner-agnostic functions in
// explore-objectives.js, from full-history data the server sends for the
// loaded coverage area (/ubersquadrat-candidates, /yard-components). This
// glue fetches it, shows the target before generating, and hands the chosen
// objective to the worker.

const OBJECTIVE_MODES = { grow_ubersquadrat: 'ubersquadrat', grow_yard: 'yard' };
// Largest bbox span the objective endpoints accept (MAX_OBJECTIVE_BBOX_DEGREES
// in app/api/planner_bp.py), a hair under.
const OBJECTIVE_MAX_BBOX_DEGREES = 1.95;
const MAX_BRIDGE_LABELS = 3;
const OBJECTIVE_STYLES = {
    // Identity magenta, as the übersquadrat outline (FAIR_WEATHER_BRAND_BOOK.md).
    square:  { color: '#A8457E', weight: 3, opacity: 0.95, dashArray: '8,6', fill: false },
    missing: { color: '#A8457E', weight: 1, fillColor: '#A8457E', fillOpacity: 0.45 },
    // Identity teal for yard gain: distinct from the cobalt/purple grids
    // and the green of claimed tiles. Two steps (some / high).
    gain: [
        null,
        { stroke: false, fillColor: '#1F8A8A', fillOpacity: 0.3 },
        { stroke: false, fillColor: '#1F8A8A', fillOpacity: 0.65 },
    ],
    bridge:  { color: '#1F8A8A', weight: 4, opacity: 0.9, dashArray: '2,8', lineCap: 'round' },
};
const OPTIMIZE_HELP = {
    tiles: 'Biggest unexplored areas within reach.',
    efficiency: 'Most new tiles per distance ridden.',
    frontier: 'Generic heuristic: favours unexplored areas bordering your rides, pushing outward. It doesn’t target your actual yard; use Grow yard for that.',
    infill: 'Generic heuristic: favours unclaimed pockets enclosed by your rides, nearest first. It doesn’t target your actual yard; use Grow yard for that.',
    grow_ubersquadrat: 'Routes through every tile still missing from the cheapest next-size square. The square and its missing tiles show on the map first.',
    grow_yard: 'Scores tiles by how much they grow your yard (tiles with all four neighbours collected), including bridges that join another cluster to it.',
};

let objectiveLayer = null;
// current: the last computed objective ({kind, zoom, coverage, data, ...}).
// choiceId: the rider's chosen square ("side:x,y"), kept across re-ranks.
const _objective = { seq: 0, current: null, choiceId: null };
const _objectiveFetchCache = new window.ExploreRefine.LruMap(8);

function objectiveKind() {
    return OBJECTIVE_MODES[document.getElementById('optimize-for-select').value] || null;
}

/** The grid a grow mode targets: the coverage grid, or in Both mode the
 *  segmented control's choice. */
function objectiveZoom() {
    const mode = getCoverageMode();
    if (mode !== 'both') return parseInt(mode, 10);
    const checked = document.querySelector('input[name="objective-grid"]:checked');
    return checked ? parseInt(checked.value, 10) : 14;
}

function objectiveCoverage(zoom) {
    return [coverageData, coverageDataSecondary].find(c => c && (c.zoom || 14) === zoom) || null;
}

/** Option names follow the grid (…inho at zoom 17), help text follows the
 *  selection, and the Both-mode grid picker shows only for a grow mode. */
function updateOptimizeForUi() {
    const select = document.getElementById('optimize-for-select');
    const mode = getCoverageMode();
    const names = (kind) => mode === 'both'
        ? (kind === 'uber' ? 'übersquadrat(inho)' : 'yard(inho)')
        : window.ExploreAchievements.names(parseInt(mode, 10))[kind].toLowerCase();
    select.querySelector('option[value="grow_ubersquadrat"]').textContent = `Grow ${names('uber')}`;
    select.querySelector('option[value="grow_yard"]').textContent = `Grow ${names('yard')}`;
    document.getElementById('optimize-for-help').textContent = OPTIMIZE_HELP[select.value] || '';
    document.getElementById('objective-grid-toggle').classList.toggle('d-none', !(objectiveKind() && mode === 'both'));
}

function setObjectiveSummary(text, { nav = false } = {}) {
    const box = document.getElementById('objective-summary');
    document.getElementById('objective-summary-text').textContent = text || '';
    box.classList.toggle('d-none', !text);
    document.getElementById('objective-prev').classList.toggle('d-none', !nav);
    document.getElementById('objective-next').classList.toggle('d-none', !nav);
}

/** The coverage area's bounds, clamped around the start to what the
 *  objective endpoints accept. */
function objectiveBounds(coverage) {
    const [south, west, north, east] = coverage.bounds;
    const s = startMarker.getLatLng();
    const half = OBJECTIVE_MAX_BBOX_DEGREES / 2;
    return [Math.max(south, s.lat - half), Math.max(west, s.lng - half),
        Math.min(north, s.lat + half), Math.min(east, s.lng + half)];
}

async function fetchObjectiveData(kind, zoom, coverage, bounds) {
    const s = startMarker.getLatLng();
    const key = JSON.stringify([kind, zoom, coverage.achievements_version || '', bounds.map(v => v.toFixed(4)),
        kind === 'ubersquadrat' ? [s.lat.toFixed(3), s.lng.toFixed(3)] : null]);
    if (_objectiveFetchCache.has(key)) return _objectiveFetchCache.get(key);
    const res = kind === 'ubersquadrat'
        ? await api.getUbersquadratCandidates(zoom, bounds, { lat: s.lat, lon: s.lng })
        : await api.getYardComponents(zoom, bounds);
    if (!res || res.status !== 'success') throw new Error((res && res.message) || 'Could not load the target');
    _objectiveFetchCache.set(key, res);
    return res;
}

/** The grow-mode target for the current inputs: ranked squares (#638) or
 *  yard gains and bridges (#639). Water comes from the coverage's
 *  roadless_runs, so re-run this once they arrive. */
async function computeObjective(kind, zoom, coverage) {
    const R = window.ExploreRefine;
    const Obj = window.ExploreObjectives;
    const bounds = objectiveBounds(coverage);
    const data = await fetchObjectiveData(kind, zoom, coverage, bounds);
    const grid = R.makeGrid(coverage);
    const s = startMarker.getLatLng();
    const start = { lat: s.lat, lon: s.lng };
    const area = selectedArea;
    const inArea = area ? (lat, lon) => R.pointInBounds([lat, lon], area) : null;
    const r = grid.tileRange;
    const base = { kind, zoom, coverage, data, bounds };

    if (kind === 'ubersquadrat') {
        const isPtp = document.getElementById('route-type-select').value === 'point_to_point';
        const end = isPtp && endMarker ? { lat: endMarker.getLatLng().lat, lon: endMarker.getLatLng().lng } : null;
        const { ranked, dropped } = Obj.rankSquareCandidates(data.candidates, {
            zoom, start, end, n: data.n, isRoadless: grid.isRoadless, inArea,
            inRange: r ? (x, y) => x >= r.minX && x <= r.maxX && y >= r.minY && y <= r.maxY : null,
        });
        return { ...base, n: data.n, ranked, dropped };
    }

    // Yard: tiles with a collected neighbour, two tiles inside the loaded
    // area (gains look two tiles out), within reach and the drawn area.
    const model = Obj.createYardModel({ has: grid.visited, isRoadless: grid.isRoadless, inputs: Obj.yardInputsFromServer(data) });
    const range = r && { minX: r.minX + 2, maxX: r.maxX - 2, minY: r.minY + 2, maxY: r.maxY - 2 };
    if (!range || range.minX > range.maxX || range.minY > range.maxY) return { ...base, model, gains: [], bridges: [] };
    const distanceKm = await resolveTargetDistanceKm();
    const reachKm = distanceKm / 4;
    const reachable = (x, y) => {
        if (x < range.minX || x > range.maxX || y < range.minY || y > range.maxY) return false;
        const c = Obj.tileCentre(x, y, zoom);
        return Obj.haversineKm(start, c) <= reachKm && (!inArea || inArea(c.lat, c.lon));
    };
    const cands = new Map();
    for (const k of grid.visited) {
        const [x, y] = Obj.parseKey(k);
        for (const [dx, dy] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) {
            const nk = `${x + dx},${y + dy}`;
            if (!grid.visited.has(nk) && !cands.has(nk) && reachable(x + dx, y + dy)) cands.set(nk, [x + dx, y + dy]);
        }
    }
    const gains = Obj.yardTileGains(model, [...cands.values()]);
    const bridges = Obj.findBridges(model, { range, canCollect: reachable, limit: MAX_BRIDGE_LABELS });
    return { ...base, model, gains, bridges };
}

/** Recompute and redraw the grow-mode target. Safe to call often: data is
 *  cached per coverage version and area, and a newer call wins. */
async function refreshObjectivePreview() {
    const seq = ++_objective.seq;
    updateOptimizeForUi();
    const kind = objectiveKind();
    if (!kind) {
        _objective.current = null;
        if (objectiveLayer) objectiveLayer.clearLayers();
        setObjectiveSummary(null);
        return null;
    }
    const zoom = objectiveZoom();
    const coverage = objectiveCoverage(zoom);
    if (!startMarker || !coverage) {
        _objective.current = null;
        if (objectiveLayer) objectiveLayer.clearLayers();
        setObjectiveSummary(startMarker ? 'Loading coverage for the target…' : 'Set a start point to see the target.');
        return null;
    }
    if (!coverage.bounds) {
        _objective.current = null;
        if (objectiveLayer) objectiveLayer.clearLayers();
        setObjectiveSummary('Zoom the map in to see the target.');
        return null;
    }
    if (!_objective.current) setObjectiveSummary('Finding the target…');
    let result;
    try {
        result = await computeObjective(kind, zoom, coverage);
    } catch (e) {
        result = { kind, zoom, coverage, error: (e && e.message) || String(e) };
    }
    if (seq !== _objective.seq) return _objective.current;
    _objective.current = result;
    drawObjective();
    return result;
}

/** The chosen square of the current übersquadrat target (or null). */
function chosenSquare() {
    const cur = _objective.current;
    if (!cur || cur.kind !== 'ubersquadrat' || !cur.ranked || !cur.ranked.length) return null;
    const i = cur.ranked.findIndex(c => `${c.side}:${c.x},${c.y}` === _objective.choiceId);
    return cur.ranked[i === -1 ? 0 : i];
}

function cycleSquare(step) {
    const cur = _objective.current;
    if (!cur || !cur.ranked || cur.ranked.length < 2) return;
    const now = cur.ranked.indexOf(chosenSquare());
    const next = cur.ranked[(now + step + cur.ranked.length) % cur.ranked.length];
    _objective.choiceId = `${next.side}:${next.x},${next.y}`;
    drawObjective();
}

function drawObjective() {
    if (!objectiveLayer) objectiveLayer = L.layerGroup().addTo(map);
    objectiveLayer.clearLayers();
    const cur = _objective.current;
    if (!cur) { setObjectiveSummary(null); return; }
    if (cur.error) { setObjectiveSummary(`Couldn’t load the target: ${cur.error}`); return; }
    const A = window.ExploreAchievements;
    const zoom = cur.zoom;

    if (cur.kind === 'ubersquadrat') {
        const sq = chosenSquare();
        if (!sq) {
            const side = cur.n + 1;
            const why = cur.dropped.area ? ' inside the drawn area'
                : cur.dropped.water ? ' (the nearby ones contain open water)' : ' within reach';
            setObjectiveSummary(`No ${side}×${side} square can be completed${why}.`);
            return;
        }
        objectiveLayer.addLayer(L.rectangle(A.squareLatLngBounds(sq.x, sq.y, sq.side, zoom),
            { ...OBJECTIVE_STYLES.square, interactive: false }));
        const opts = tileRectOptions(OBJECTIVE_STYLES.missing, sq.missing.length);
        for (const [x, y] of sq.missing) {
            const b = window.ExploreRefine.tileBounds(x, y, zoom);
            objectiveLayer.addLayer(L.rectangle([[b[0], b[1]], [b[2], b[3]]], opts));
        }
        const dist = window.formatDistance ? window.formatDistance(sq.estKm, 0) : `${Math.round(sq.estKm)} km`;
        let text = A.formatSquareSummary(sq, dist);
        if (sq.lookahead) text += ' (lookahead)';
        if (cur.ranked.length > 1) text += ` · ${cur.ranked.indexOf(sq) + 1} of ${cur.ranked.length}`;
        setObjectiveSummary(text, { nav: cur.ranked.length > 1 });
        return;
    }

    // Yard: gain shading in two steps, plus the best bridges labelled.
    const buckets = [[], [], []];
    for (const g of cur.gains) buckets[A.gainBucket(g.gain)].push(g);
    for (const b of cur.bridges) for (const [x, y] of b.tiles) buckets[2].push({ x, y });
    const total = buckets[1].length + buckets[2].length;
    for (const level of [1, 2]) {
        const opts = tileRectOptions(OBJECTIVE_STYLES.gain[level], total);
        for (const { x, y } of buckets[level]) {
            const b = window.ExploreRefine.tileBounds(x, y, zoom);
            objectiveLayer.addLayer(L.rectangle([[b[0], b[1]], [b[2], b[3]]], opts));
        }
    }
    cur.bridges.slice(0, MAX_BRIDGE_LABELS).forEach((b) => {
        const latlngs = b.path.map(([x, y]) => { const c = window.ExploreObjectives.tileCentre(x, y, zoom); return [c.lat, c.lon]; });
        if (latlngs.length < 2) return;
        // Numbers only: Leaflet renders tooltip strings as HTML.
        L.polyline(latlngs, OBJECTIVE_STYLES.bridge)
            .bindTooltip(`+${Number(b.gain).toLocaleString()} if bridged`, { permanent: true, direction: 'center', className: 'objective-bridge-tooltip' })
            .addTo(objectiveLayer);
    });
    const names = A.names(zoom);
    let text = `${names.yard} ${(cur.data.yard_size || 0).toLocaleString()}`;
    text += cur.gains.length
        ? ` · ${cur.gains.length.toLocaleString()} tile${cur.gains.length === 1 ? '' : 's'} in reach grow it`
        : ` · no tile in reach grows it`;
    if (cur.bridges.length) {
        const b = cur.bridges[0];
        text += ` · bridge +${b.gain.toLocaleString()} for ${b.tiles.length} tile${b.tiles.length === 1 ? '' : 's'}`;
    }
    setObjectiveSummary(text);
}

/** The worker's `objective` for a run, from a fresh target (water data may
 *  have arrived since the preview). Returns {objective} or {message} when
 *  there is nothing to aim at. */
async function objectiveForRun() {
    const cur = await refreshObjectivePreview();
    if (!cur) return { message: 'The grow target isn’t ready yet — set a start point and wait for coverage.' };
    if (cur.error) return { message: `Couldn’t load the grow target: ${cur.error}` };
    if (cur.kind === 'ubersquadrat') {
        const sq = chosenSquare();
        if (!sq) return { message: document.getElementById('objective-summary-text').textContent };
        return { objective: { kind: 'ubersquadrat', zoom: cur.zoom, side: sq.side, x: sq.x, y: sq.y, missing: sq.missing } };
    }
    if (!cur.gains.length && !cur.bridges.length) {
        return { message: `No tile within reach grows your ${window.ExploreAchievements.names(cur.zoom).yard.toLowerCase()} — try a longer distance or another start point.` };
    }
    return { objective: { kind: 'yard', zoom: cur.zoom, components: cur.data } };
}

function initObjectiveControls() {
    document.getElementById('optimize-for-select').addEventListener('change', () => { refreshObjectivePreview(); });
    document.querySelectorAll('input[name="objective-grid"]').forEach(el =>
        el.addEventListener('change', () => { refreshObjectivePreview(); }));
    document.getElementById('objective-prev').addEventListener('click', () => cycleSquare(-1));
    document.getElementById('objective-next').addEventListener('click', () => cycleSquare(1));
    updateOptimizeForUi();
}

// #579 — below map zoom 10, loadCoverage() requests full-history coverage
// with no bounds, and drawTileGrid()/renderNewTiles() can end up building one
// L.rectangle per visited tile: tens of thousands of individual SVG-backed
// DOM nodes freezes the map, especially on a phone. Leaflet's canvas
// renderer batches every vector layer assigned to it onto one shared
// <canvas> instead of one DOM element each, so sharing a single L.canvas()
// instance across a grid keeps the tile count high without the per-tile DOM
// cost. Applied only once a draw call's tile count crosses this threshold —
// below it, SVG's crisper rendering and per-tile hit-testing (harmless at
// normal bounded-viewport counts) stay the default.
const TILE_CANVAS_RENDER_THRESHOLD = 2000;
const tileCanvasRenderer = L.canvas({ padding: 0.5 });

/** Rectangle style/options for one draw call: adds the shared canvas
 *  renderer once `tileCount` crosses TILE_CANVAS_RENDER_THRESHOLD so the
 *  whole batch renders onto one canvas instead of one DOM node per tile. */
function tileRectOptions(style, tileCount) {
    return tileCount > TILE_CANVAS_RENDER_THRESHOLD
        ? { ...style, interactive: false, renderer: tileCanvasRenderer }
        : { ...style, interactive: false };
}

// Visited-tile coverage styles, keyed by grid rather than primary/secondary
// so a squadrat always looks like a squadrat whichever grid mode is selected.
// Squadrats are brand cobalt (--accent), squadratinhos the brand's identity
// purple (FAIR_WEATHER_BRAND_BOOK.md "Identity" set), so the two grids differ
// in hue, not just lightness. Neither is the Squadrats green used for newly
// claimed tiles (TILE_STYLE_NEW below), so "already have this" and "this
// route would claim it" never look alike.
//
// Each grid has four styles:
//   tile / tileBoth — ordinary visited tiles, on their own or in "both" mode.
//                     In "both" mode the squadrat grid is mostly outline, so
//                     the squadratinhos can show through on top of it.
//   yard / yardBoth — tiles in the yard (largest group whose tiles all have
//                     four collected neighbours). They get a denser fill with
//                     no per-tile stroke, so the yard reads as one solid region.
//   outline         — heavy, darker line around the yard's edge. Squadrat yard
//                     is solid, yardinho dashed, so the two outlines can't be
//                     confused where they overlap.
//   ubersquadrat    — the largest fully collected square (#637): an outline
//                     only, in the identity magenta, solid / dashed like the
//                     yard outlines.
const TILE_GRID_STYLES = {
    14: {
        tile:     { color: '#0B6FA6', weight: 0.5, fillColor: '#0B6FA6', fillOpacity: 0.28 },
        tileBoth: { color: '#0B6FA6', weight: 1.5, fillColor: '#0B6FA6', fillOpacity: 0.08 },
        yard:     { stroke: false, fillColor: '#0B6FA6', fillOpacity: 0.5 },
        yardBoth: { stroke: false, fillColor: '#0B6FA6', fillOpacity: 0.2 },
        outline:  { color: '#063F5F', weight: 4, opacity: 0.95 },
        ubersquadrat: { color: '#A8457E', weight: 4, opacity: 0.95 },
    },
    17: {
        tile:     { color: '#7A4FA0', weight: 0.5, fillColor: '#7A4FA0', fillOpacity: 0.3 },
        tileBoth: { color: '#7A4FA0', weight: 0.5, fillColor: '#7A4FA0', fillOpacity: 0.35 },
        yard:     { stroke: false, fillColor: '#7A4FA0', fillOpacity: 0.6 },
        yardBoth: { stroke: false, fillColor: '#7A4FA0', fillOpacity: 0.6 },
        outline:  { color: '#43285C', weight: 2.5, opacity: 0.95, dashArray: '6,4' },
        ubersquadrat: { color: '#A8457E', weight: 2.5, opacity: 0.95, dashArray: '6,4' },
    },
};

/**
 * Render the visited-tile coverage grid(s), each with its yard highlighted.
 * In "both" mode the squadrat (primary) grid is drawn underneath, mostly as
 * outline, and the squadratinho (secondary) grid is drawn filled on top.
 */
// Signature of what renderTiles() last drew (#661): a pan that loads the
// same tiles no longer tears down and rebuilds thousands of rectangles.
let _renderedTilesSignature = null;

function renderTiles(primary, secondary) {
    const zooms = [primary, secondary].filter(Boolean).map(c => c.zoom || 14);
    const signature = window.ExploreRefine.coverageSignature(primary) + '|' +
        (secondary ? window.ExploreRefine.coverageSignature(secondary) : '-') + '|' +
        window.ExploreAchievements.signature(zooms);
    if (signature === _renderedTilesSignature) return;
    _renderedTilesSignature = signature;

    tileLayer.clearLayers();
    tileLayerSecondary.clearLayers();

    const both = !!secondary;
    const outlines = [drawTileGrid(tileLayer, primary, both)];
    if (secondary) {
        outlines.push(drawTileGrid(tileLayerSecondary, secondary, both));
    }
    // Yard outlines go on top of every fill — otherwise the squadratinho fill
    // would cover the squadrat yard's edge. The dashed yardinho outline is
    // added last so it stays visible where it runs along the squadrat one.
    const top = both ? tileLayerSecondary : tileLayer;
    outlines.forEach(o => { if (o) top.addLayer(o); });
    // Übersquadrat(inho) squares last: an outline only, so it never hides
    // the yard fill underneath it (#637).
    for (const zoom of zooms) {
        const bounds = window.ExploreAchievements.ubersquadratBounds(zoom);
        if (!bounds) continue;
        const styles = TILE_GRID_STYLES[zoom] || TILE_GRID_STYLES[14];
        top.addLayer(L.rectangle(bounds, { ...styles.ubersquadrat, fill: false, interactive: false }));
    }
}

/** Draw one zoom level's visited tiles as rectangles, computing each tile's
 *  lat/lon boundary from its `x,y` grid key (same math as renderNewTiles).
 *  Yard tiles get the denser yard fill. Returns the yard's outline polyline
 *  (or null when there's no yard) for the caller to add above all fills.
 *
 *  The yard comes from /api/exploration/achievements (#637, via
 *  ExploreAchievements), computed over the full ride history. Recomputing it
 *  from `visited` here would make it depend on the map view, because
 *  `visited` only holds the loaded area's tiles and a neighbour outside that
 *  area looks uncollected. Until it arrives (or when hidden) no yard is
 *  drawn. The outline is drawn for the whole yard, even where it runs past
 *  the loaded area. */
function drawTileGrid(layerGroup, coverage, both) {
    const visited = coverage && coverage.visited;
    if (!visited || typeof visited !== 'object') return null;
    const zoom = coverage.zoom || 14;
    const styles = TILE_GRID_STYLES[zoom] || TILE_GRID_STYLES[14];
    const n = Math.pow(2, zoom);
    const keys = Object.keys(visited);
    const yard = window.ExploreAchievements.yardKeys(zoom);
    // #579 — one rectOptions computation per draw call (not per tile) so a
    // large full-history grid shares one canvas renderer instead of paying
    // per-tile DOM cost.
    const rectOptions = tileRectOptions(both ? styles.tileBoth : styles.tile, keys.length);
    const yardOptions = tileRectOptions(both ? styles.yardBoth : styles.yard, keys.length);

    for (const key of keys) {
        const [x, y] = key.split(',').map(Number);
        const west  = x / n * 360 - 180;
        const east  = (x + 1) / n * 360 - 180;
        const north = Math.atan(Math.sinh(Math.PI * (1 - 2 * y / n)))       * 180 / Math.PI;
        const south = Math.atan(Math.sinh(Math.PI * (1 - 2 * (y + 1) / n))) * 180 / Math.PI;
        const rect = L.rectangle([[south, west], [north, east]], yard.has(key) ? yardOptions : rectOptions);
        layerGroup.addLayer(rect);
    }
    if (!yard.size) return null;
    // One multi-segment polyline for the whole outline, not one per edge.
    return L.polyline(ExploreRefine.tileSetOutline(yard, zoom),
        tileRectOptions(styles.outline, keys.length));
}

// Confirmed new tiles a route will claim (Phase 2, exact road-route crossing): bright Squadrats-green
const TILE_STYLE_NEW = { color: '#2e7d32', weight: 0.5, fillColor: '#4caf50', fillOpacity: 0.65 };
// Phase-1 candidate target zone (flood-filled unvisited area a route is aimed at, NOT a claim
// yet — the straight-line preview only touches one corner of it): muted outline, no solid fill,
// so it reads as "search area" rather than "tiles this route will claim."
const TILE_STYLE_CANDIDATE = { color: '#8a8f98', weight: 1, fillColor: '#8a8f98', fillOpacity: 0.12, dashArray: '3,3' };

/**
 * Render highlight rectangles for a set of tiles, computing each tile's
 * lat/lon boundary from its zoom-level key.
 * newTilesByZoom: [{zoom, tiles: [{x, y}]}]
 *
 * `phase` selects the visual treatment: 'candidate' (Phase 1 — a flood-filled
 * target zone the route is merely aimed at) or 'claimed' (Phase 2 — tiles the
 * real routed line actually crosses, verified via find_new_tiles). The two
 * must never look the same — otherwise a candidate zone the route hasn't
 * actually touched reads as an already-claimed tile.
 *
 * When `direction` is given, any rectangles previously rendered for that
 * direction are removed first — this lets Phase 2 (#493, #529) replace a
 * direction's speculative Phase-1 candidate highlight with the set of tiles
 * the real road route actually crosses, without disturbing the other 3
 * directions.
 */
function renderNewTiles(newTilesByZoom, direction = null, phase = 'claimed') {
    if (direction && _newTileRectsByDirection[direction]) {
        _newTileRectsByDirection[direction].forEach(r => newTilesLayer.removeLayer(r));
    }
    const style = phase === 'candidate' ? TILE_STYLE_CANDIDATE : TILE_STYLE_NEW;
    // #579 — same canvas-renderer threshold as drawTileGrid(); a frontier/
    // infill scan over a large full-history grid can also surface a big
    // candidate-zone tile count.
    const totalTiles = (newTilesByZoom || []).reduce((sum, g) => sum + (g.tiles ? g.tiles.length : 0), 0);
    const rectOptions = tileRectOptions(style, totalTiles);
    const rects = [];
    for (const { zoom, tiles } of newTilesByZoom || []) {
        const n = Math.pow(2, zoom);
        for (const { x, y } of tiles) {
            const west  = x / n * 360 - 180;
            const east  = (x + 1) / n * 360 - 180;
            const north = Math.atan(Math.sinh(Math.PI * (1 - 2 * y / n)))       * 180 / Math.PI;
            const south = Math.atan(Math.sinh(Math.PI * (1 - 2 * (y + 1) / n))) * 180 / Math.PI;
            const rect = L.rectangle([[south, west], [north, east]], rectOptions);
            newTilesLayer.addLayer(rect);
            rects.push(rect);
        }
    }
    if (direction) _newTileRectsByDirection[direction] = rects;
}

// ── Route generation ────────────────────────────────────────────

/**
 * Tonal colour pairs per direction (#409).
 * base  = Phase-2 road polyline + badge swatch.
 * light = Phase-1 dashed preview (lower saturation).
 *
 * #569: this is the canonical source — plans/v0.6.0/DESIGN_PRINCIPLES.md §4
 * "Map Routes" had drifted to a generic, never-implemented Bootstrap
 * green/red/blue/yellow set that also collided with that doc's own
 * success/danger semantic colors. The doc was updated to match this palette
 * rather than the other way around: it's the more deliberate, more recent
 * design (compass-direction-keyed with a light/base tonal pair per
 * direction for the two-phase preview), and reusing that doc's success
 * green / danger red as an arbitrary per-direction identity color would
 * risk a route reading as "good"/"bad" rather than merely "northeast."
 */
const ROUTE_PALETTE = {
    NE: { base: '#0d6efd', light: '#7ab5fe' },
    SE: { base: '#e8690e', light: '#f5ac71' },
    SW: { base: '#6f42c1', light: '#b094dd' },
    NW: { base: '#0f9e7a', light: '#6fd4bb' },
};
const _PALETTE_ORDER = ['NE', 'SE', 'SW', 'NW'];
function _paletteFor(dirOrIndex) {
    if (typeof dirOrIndex === 'string' && ROUTE_PALETTE[dirOrIndex]) return ROUTE_PALETTE[dirOrIndex];
    return ROUTE_PALETTE[_PALETTE_ORDER[dirOrIndex % 4]];
}

const DIRECTION_LABELS = { NE: 'Northeast', SE: 'Southeast', SW: 'Southwest', NW: 'Northwest' };
const SHAPE_LABELS = { loop: 'Loop', out_and_back: 'Out-and-back', point_to_point: 'Point-to-point' };

// Per-direction Phase-1 polyline references, keyed by direction ('NE', etc.)
const _phase1Polylines = {};
// Per-direction Phase-2 polyline references
const _phase2Polylines = {};
// Per-direction new-tile highlight rectangles (#493), so Phase 2 verification
// can replace one direction's highlight with ground truth without touching
// the other three directions' Phase-1 previews.
const _newTileRectsByDirection = {};

// ── Highlight / deselect state (#407 + #408) ─────────────────────

let _selectedDirection = null;
const _BASE_STYLE_P1 = { weight: 3, opacity: 0.8 };
const _BASE_STYLE_P2 = { weight: 4, opacity: 1.0 };
const _DIM_OPACITY    = 0.25;
// Neutral gray a dimmed line is recolored to, so an unselected route reads as
// "faded out of the picture" rather than just a lower-alpha version of its
// original hue — at _DIM_OPACITY alone, saturated palette colors (particularly
// the blue and orange) were still clearly recognizable next to the selected
// route instead of receding.
const _DIM_COLOR = '#adb5bd';

function _dimLine(line, dimmedWeight) {
    if (line._origColor === undefined) line._origColor = line.options.color;
    line.setStyle({ color: _DIM_COLOR, weight: dimmedWeight, opacity: _DIM_OPACITY });
}

function _undimLine(line, style) {
    line.setStyle({ ...style, color: line._origColor !== undefined ? line._origColor : line.options.color });
}

function highlightRoute(dir) {
    if (_selectedDirection === dir) { clearHighlight(); return; }
    _selectedDirection = dir;
    Object.keys(_phase1Polylines).forEach(k => {
        const line = _phase1Polylines[k];
        if (k === dir) _undimLine(line, { weight: 5, opacity: 1.0 });
        else _dimLine(line, _BASE_STYLE_P1.weight);
    });
    Object.keys(_phase2Polylines).forEach(k => {
        _phase2Polylines[k].forEach(line => {
            if (k === dir) _undimLine(line, { weight: 6, opacity: 1.0 });
            else _dimLine(line, _BASE_STYLE_P2.weight);
        });
    });
    document.querySelectorAll('.route-badge').forEach(el => {
        el.classList.toggle('route-badge--selected', el.dataset.direction === dir);
        el.classList.toggle('route-badge--dimmed',   el.dataset.direction !== dir);
    });
    const activeBadge = document.querySelector(`.route-badge[data-direction="${dir}"]`);
    if (activeBadge) activeBadge.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    const activeLines = _phase2Polylines[dir] || (_phase1Polylines[dir] ? [_phase1Polylines[dir]] : []);
    if (activeLines.length) {
        try {
            const bounds = activeLines[0].getBounds();
            for (let i = 1; i < activeLines.length; i++) bounds.extend(activeLines[i].getBounds());
            map.fitBounds(bounds, { padding: [32, 32] });
        } catch (_) {}
    }
}

function clearHighlight() {
    _selectedDirection = null;
    Object.keys(_phase1Polylines).forEach(k => _undimLine(_phase1Polylines[k], _BASE_STYLE_P1));
    Object.keys(_phase2Polylines).forEach(k => {
        _phase2Polylines[k].forEach(line => _undimLine(line, _BASE_STYLE_P2));
    });
    document.querySelectorAll('.route-badge').forEach(el =>
        el.classList.remove('route-badge--selected', 'route-badge--dimmed'));
}

/**
 * Draw small arrowhead triangles along `coords`, spaced adaptively rather
 * than at a fixed interval: an arrow is placed once at least MIN_SPACING
 * has passed AND either MAX_SPACING is reached or the route has turned
 * enough to need a fresh direction cue. A long straight stretch of road
 * only gets an occasional arrow; a winding stretch gets one each time it
 * bends meaningfully, but never closer together than MIN_SPACING (dense
 * GPS/routing points would otherwise produce an overlapping arrow cluster).
 * Each arrow is a filled L.polygon added to routeLayer.
 * `coords` is an array of [lat, lng] pairs.
 */
function addArrows(coords, color) {
    const ARROW_SIZE_DEG = 0.0004; // ~40m half-length at mid-latitudes
    const MIN_SPACING_METERS = 800;
    const MAX_SPACING_METERS = 6000;
    const TURN_THRESHOLD_DEG = 30; // accumulated heading change that forces a new arrow
    const EARTH_RADIUS_M = 6371000;

    function segmentLengthMeters(lat1, lng1, lat2, lng2) {
        const dLat = (lat2 - lat1) * Math.PI / 180;
        const dLng = (lng2 - lng1) * Math.PI / 180 * Math.cos(lat1 * Math.PI / 180);
        return EARTH_RADIUS_M * Math.sqrt(dLat * dLat + dLng * dLng);
    }

    function bearingDeg(lat1, lng1, lat2, lng2) {
        const dLat = lat2 - lat1;
        const dLng = (lng2 - lng1) * Math.cos(lat1 * Math.PI / 180);
        return Math.atan2(dLng, dLat) * 180 / Math.PI;
    }

    function angleDiffDeg(a, b) {
        let diff = (a - b) % 360;
        if (diff > 180) diff -= 360;
        if (diff < -180) diff += 360;
        return Math.abs(diff);
    }

    let distSinceLastArrow = MIN_SPACING_METERS; // force an arrow near the start
    let headingSinceLastArrow = null; // bearing at the last-placed arrow

    for (let i = 0; i < coords.length - 1; i++) {
        const [lat1, lng1] = coords[i];
        const [lat2, lng2] = coords[i + 1];
        const segLen = segmentLengthMeters(lat1, lng1, lat2, lng2);
        if (segLen === 0) continue;

        distSinceLastArrow += segLen;
        const bearing = bearingDeg(lat1, lng1, lat2, lng2);
        const turned = headingSinceLastArrow !== null &&
            angleDiffDeg(bearing, headingSinceLastArrow) >= TURN_THRESHOLD_DEG;

        const dueToDistance = distSinceLastArrow >= MAX_SPACING_METERS;
        const dueToTurn = distSinceLastArrow >= MIN_SPACING_METERS && turned;
        if (!dueToDistance && !dueToTurn) continue;

        distSinceLastArrow = 0;
        headingSinceLastArrow = bearing;

        // Midpoint
        const midLat = (lat1 + lat2) / 2;
        const midLng = (lng1 + lng2) / 2;

        // Direction vector (screen space approx — correct enough at any reasonable zoom)
        const dLat = lat2 - lat1;
        const dLng = (lng2 - lng1) * Math.cos(midLat * Math.PI / 180);
        const len = Math.sqrt(dLat * dLat + dLng * dLng);
        if (len === 0) continue;
        const uLat = dLat / len;
        const uLng = dLng / len / Math.cos(midLat * Math.PI / 180);

        // Arrow tip (forward), two base corners (perpendicular)
        const tip  = [midLat + uLat * ARROW_SIZE_DEG,       midLng + uLng * ARROW_SIZE_DEG];
        const base1 = [midLat - uLat * ARROW_SIZE_DEG * 0.6 - uLng * ARROW_SIZE_DEG * 0.5,
                        midLng - uLng * ARROW_SIZE_DEG * 0.6 + uLat * ARROW_SIZE_DEG * 0.5];
        const base2 = [midLat - uLat * ARROW_SIZE_DEG * 0.6 + uLng * ARROW_SIZE_DEG * 0.5,
                        midLng - uLng * ARROW_SIZE_DEG * 0.6 - uLat * ARROW_SIZE_DEG * 0.5];

        routeLayer.addLayer(L.polygon([tip, base1, base2], {
            color,
            fillColor: color,
            fillOpacity: 0.9,
            weight: 0,
            interactive: false,
        }));
    }
}

async function generateRoute() {
    if (!explorationWorker) {
        if (typeof showToast === 'function') showToast('Web Workers not supported', 'error');
        return;
    }
    if (!startMarker) {
        if (typeof showToast === 'function') showToast('Click the map to set a start point', 'warning');
        return;
    }
    const mode = getCoverageMode();
    if (!coverageData || (mode === 'both' && !coverageDataSecondary)) {
        if (typeof showToast === 'function') showToast('Load coverage data first', 'warning');
        return;
    }

    const btn = document.getElementById('generate-route-btn');
    const statusEl = document.getElementById('worker-status');
    const spinnerEl = document.getElementById('worker-spinner');
    const runId = ++_runSeq;
    _generating = true;
    btn.disabled = true;
    spinnerEl.classList.remove('d-none');
    try {
        await generateRouteRun(runId, mode, btn, statusEl, spinnerEl);
    } catch (e) {
        // Anything unexpected before the worker takes over must not leave
        // the button disabled and the spinner running.
        if (runId === _runSeq) {
            _generating = false;
            spinnerEl.classList.add('d-none');
            statusEl.textContent = `Route generation failed: ${e.message || e}`;
            updateWorkflowState();
        }
    }
}

async function generateRouteRun(runId, mode, btn, statusEl, spinnerEl) {
    await awaitRoadlessData(statusEl);
    if (runId !== _runSeq) return;

    // Grow modes (#638, #639): the target is computed after the water wait
    // above, so a square with open water is never chosen.
    let objective = null;
    if (objectiveKind()) {
        statusEl.textContent = 'Finding the grow target…';
        const res = await objectiveForRun();
        if (runId !== _runSeq) return;
        if (!res.objective) {
            _generating = false;
            spinnerEl.classList.add('d-none');
            updateWorkflowState();
            statusEl.textContent = res.message;
            return;
        }
        objective = res.objective;
    }
    statusEl.textContent = 'Computing exploration routes…';

    clearHighlight();
    waypointMarkers.clearLayers();
    newTilesLayer.clearLayers();
    routeLayer.clearLayers();
    document.getElementById('route-list').innerHTML = '';
    _phase1Candidates = {};
    Object.keys(_phase1Polylines).forEach(k => delete _phase1Polylines[k]);
    Object.keys(_phase2Polylines).forEach(k => delete _phase2Polylines[k]);
    Object.keys(_newTileRectsByDirection).forEach(k => delete _newTileRectsByDirection[k]);

    const startPos = startMarker.getLatLng();
    const distanceKm = await resolveTargetDistanceKm();
    const optimizeFor = document.getElementById('optimize-for-select').value;

    let routeCount = 0;

    // #565 — generate-then-plot used to require a separate manual "Plot road
    // route" tap per compass direction (up to 4), each firing up to 12 ORS
    // calls. Track the highest-scored Phase-1 candidate (by unvisited-tile
    // count, the same metric the worker's own zone scoring/insertion-tour
    // construction is optimizing for) as routes stream in, so the 'done'
    // handler can auto-plot it without the rider having to pick first.
    let bestRoute = null;
    let bestBadge = null;
    let bestScore = -Infinity;
    // #568 — lightweight Phase-1 route data collected as it streams in, so a
    // successful generation can be persisted to localStorage as the
    // last-known-good fallback for a later failed load.
    const generatedRoutesForCache = [];

    const slowHintTimer = setTimeout(() => {
        statusEl.textContent += ' — still working, larger search areas can take longer…';
    }, 8000);

    const stopWorking = () => {
        clearTimeout(slowHintTimer);
        if (runId !== _runSeq) return;
        _generating = false;
        spinnerEl.classList.add('d-none');
        updateWorkflowState();
    };

    explorationWorker.onmessage = (e) => {
        const msg = e.data;
        // Drop anything from an earlier, abandoned run.
        if (msg.runId !== runId || runId !== _runSeq) return;

        if (msg.type === 'progress') {
            statusEl.textContent = msg.message;
            return;
        }

        if (msg.type === 'route') {
            // Phase 1 result: render dashed preview and add badge with "Plot road route" button.
            renderRoute(msg.route, routeCount);
            const badge = addRouteListItem(msg.route, routeCount, distanceKm);
            // Highlight the candidate target zone this route is aimed at (not a claim yet).
            renderNewTiles(msg.route.newTilesByZoom, msg.route.direction, 'candidate');
            // Store Phase-1 candidate data for iterative refinement.
            if (msg.candidates) {
                _phase1Candidates[msg.route.direction] = msg.candidates;
            }
            // Grow yard: the best route is the one that grows the yard most.
            const o = msg.route.objective;
            const score = (o && o.kind === 'yard') ? o.after - o.before
                : (msg.route.stats && typeof msg.route.stats.unvisited === 'number') ? msg.route.stats.unvisited : 0;
            if (score > bestScore) {
                bestScore = score;
                bestRoute = msg.route;
                bestBadge = badge;
            }
            generatedRoutesForCache.push(msg.route);
            routeCount++;
            statusEl.textContent = `Found ${routeCount} route${routeCount > 1 ? 's' : ''} so far…`;
            return;
        }

        if (msg.type === 'done') {
            stopWorking();
            if (routeCount > 0) {
                const bestLabel = DIRECTION_LABELS[bestRoute.direction] || bestRoute.direction;
                statusEl.textContent = `${routeCount} route${routeCount > 1 ? 's' : ''} generated — auto-plotting the best route (${bestLabel})…`;
                map.fitBounds(routeLayer.getBounds(), { padding: [40, 40] });
                // #568 — persist this successful generation's Phase-1 result
                // as the last-known-good fallback for a later failed load.
                saveLastRoutesCache({
                    savedAt: Date.now(),
                    distanceKm,
                    uiShape: shape,
                    start: { lat: startPos.lat, lon: startPos.lng },
                    end: endPos ? { lat: endPos.lat, lon: endPos.lng } : null,
                    routes: generatedRoutesForCache,
                });
                // Auto-plot the top-scored direction so the common case (any
                // good new-tile route, now) takes one tap instead of
                // generate -> compare -> pick -> wait. The other directions'
                // "Plot road route" buttons stay available for anyone who
                // wants to compare/override.
                if (bestBadge) {
                    plotRoadRoute(bestRoute.direction, bestRoute, distanceKm, bestBadge);
                }
            } else {
                statusEl.textContent = objective
                    ? (objective.kind === 'yard'
                        ? 'No yard-growing tile within reach was worth the ride — try a longer distance or another start point'
                        : 'No route could reach the square’s missing tiles — try a longer distance')
                    : 'No unclaimed tiles within reach were worth the ride — try a longer distance, a different start point, or the Squadrats grid';
                offerCachedRoutesFallback(statusEl);
            }
            return;
        }

        if (msg.type === 'error') {
            stopWorking();
            statusEl.textContent = msg.message || 'Route generation failed';
            offerCachedRoutesFallback(statusEl);
        }
    };

    explorationWorker.onerror = (err) => {
        stopWorking();
        statusEl.textContent = 'Worker error: ' + err.message;
        offerCachedRoutesFallback(statusEl);
    };

    if (runId !== _runSeq) { stopWorking(); return; }
    const shape = document.getElementById('route-type-select').value; // 'loop' | 'out_and_back' | 'point_to_point'
    const routeType = shape === 'point_to_point' ? 'point_to_point' : 'round_trip';
    const endPos = (routeType === 'point_to_point' && endMarker) ? endMarker.getLatLng() : null;
    const wind = await getSessionWind();

    // #540 — one-off ORS call for the direct origin->destination route,
    // reused both to size Phase 1's search radius below and by
    // plotRoadRoute() later to decide whether a Phase-2 variant should
    // expand to hit the requested distance ("wild") or accept the
    // efficient route as-is.
    _ptpEfficientKm = null;
    if (endPos) {
        const cacheKey = ptpEfficientKmCacheKey(startPos, endPos);
        if (_ptpEfficientKmCache && _ptpEfficientKmCache.key === cacheKey && Date.now() < _ptpEfficientKmCache.expiresAt) {
            _ptpEfficientKm = _ptpEfficientKmCache.distanceKm;
        } else {
            try {
                const surfacePref = document.getElementById('surface-preference-select').value;
                const res = await api.getExplorationRoute({
                    waypoints: [[startPos.lat, startPos.lng], [endPos.lat, endPos.lng]],
                    surfacePreference: surfacePref,
                });
                if (res && res.status === 'success') {
                    _ptpEfficientKm = res.distance_km;
                    _ptpEfficientKmCache = { key: cacheKey, distanceKm: res.distance_km, expiresAt: Date.now() + PTP_EFFICIENT_KM_CACHE_TTL_MS };
                }
            } catch (e) {
                // Leave null — treated as "wild" (unknown baseline, don't restrict).
            }
        }
    }
    const ptpWild = !endPos || _ptpEfficientKm == null || distanceKm > _ptpEfficientKm * PTP_WILD_MULTIPLIER;
    if (runId !== _runSeq) { stopWorking(); return; }

    explorationWorker.postMessage({
        runId,
        start: { lat: startPos.lat, lon: startPos.lng },
        end: endPos ? { lat: endPos.lat, lon: endPos.lng } : null,
        distanceKm,
        mode: 'tiles',
        routeType,
        shape,
        coverageData,
        coverageDataSecondary: mode === 'both' ? coverageDataSecondary : null,
        optimizeFor,
        areaBounds: selectedArea,
        windDirectionDeg: wind ? wind.windDirectionDeg : null,
        windSpeedKph: wind ? wind.windSpeedKph : null,
        unitSystem: window.getUnitSystem(),
        ptpEfficientKm: _ptpEfficientKm,
        ptpWild,
        isPtpCorridor: routeType === 'point_to_point' && _coverageIsCorridor,
        objective,
    });
}

/**
 * #405 — Workout combo: fetch today's recommendation, use its start location
 * and corridor to constrain the exploration worker toward nearby unvisited tiles.
 */
async function generateWorkoutCombo() {
    if (!explorationWorker || !isCoverageReady()) return;

    const statusEl = document.getElementById('worker-status');
    const spinnerEl = document.getElementById('worker-spinner');
    const comboBtn = document.getElementById('workout-combo-btn');
    const runId = ++_runSeq;
    _generating = true;
    comboBtn.disabled = true;
    spinnerEl.classList.remove('d-none');
    statusEl.textContent = 'Fetching today\'s workout recommendation…';

    const finish = (message) => {
        if (runId !== _runSeq) return;
        _generating = false;
        spinnerEl.classList.add('d-none');
        if (message != null) statusEl.textContent = message;
        updateWorkflowState();
    };

    try {
        await generateWorkoutComboRun(runId, statusEl, finish);
    } catch (e) {
        finish(`Workout combo failed: ${e.message || e}`);
    }
}

async function generateWorkoutComboRun(runId, statusEl, finish) {
    let rec;
    try {
        rec = await api.getRecommendation();
    } catch (e) {
        finish('No workout recommendation available for today.');
        return;
    }
    if (runId !== _runSeq) return;

    if (!rec || rec.status !== 'success' || !rec.recommended_route) {
        finish('No workout recommendation available for today.');
        return;
    }

    const workoutRoute = rec.recommended_route;
    const coords = workoutRoute.coordinates || [];
    if (coords.length === 0) {
        finish('Workout recommendation has no route coordinates.');
        return;
    }

    // The combo always starts where the workout starts. Previously an existing
    // start pin elsewhere was kept, so the worker generated from the workout
    // start but previews and road routes were drawn from the pin.
    const [startLat, startLon] = coords[0];
    const pinPos = startMarker && startMarker.getLatLng();
    if (!pinPos || Math.abs(pinPos.lat - startLat) > 1e-6 || Math.abs(pinPos.lng - startLon) > 1e-6) {
        setStart(startLat, startLon, `Workout start: ${workoutRoute.name || 'Route'}`);
        // Coverage has to cover the new start before generating.
        statusEl.textContent = 'Loading coverage around the workout start…';
        await loadCoverage();
        if (runId !== _runSeq) return;
        if (!isCoverageReady()) {
            finish('Coverage for the workout start could not be loaded.');
            return;
        }
    }

    // /api/recommendation already reports distance in km
    // (commute_service: rep.distance / 1000); dividing again turned a 15 km
    // commute into a 15 m target, so the combo never found anything.
    const distanceKm = workoutRoute.distance ? Number(workoutRoute.distance) : parseFloat(document.getElementById('distance-slider').value);
    // The grow modes (#638, #639) target an achievement, not a corridor:
    // the combo falls back to most new tiles for them.
    const optimizeFor = objectiveKind() ? 'tiles' : document.getElementById('optimize-for-select').value;
    const mode = getCoverageMode();

    clearHighlight();
    waypointMarkers.clearLayers();
    newTilesLayer.clearLayers();
    routeLayer.clearLayers();
    document.getElementById('route-list').innerHTML = '';
    _phase1Candidates = {};
    Object.keys(_phase1Polylines).forEach(k => delete _phase1Polylines[k]);
    Object.keys(_phase2Polylines).forEach(k => delete _phase2Polylines[k]);
    Object.keys(_newTileRectsByDirection).forEach(k => delete _newTileRectsByDirection[k]);

    let routeCount = 0;
    explorationWorker.onmessage = (e) => {
        const msg = e.data;
        if (msg.runId !== runId || runId !== _runSeq) return; // abandoned run
        if (msg.type === 'progress') { statusEl.textContent = msg.message; return; }
        if (msg.type === 'route') {
            renderRoute(msg.route, routeCount);
            // Label as workout combo.
            addRouteListItem(msg.route, routeCount, distanceKm, '· Workout combo');
            renderNewTiles(msg.route.newTilesByZoom, msg.route.direction, 'candidate');
            if (msg.candidates) _phase1Candidates[msg.route.direction] = msg.candidates;
            routeCount++;
            statusEl.textContent = `Found ${routeCount} workout-combo route${routeCount > 1 ? 's' : ''} so far…`;
            return;
        }
        if (msg.type === 'done') {
            finish(routeCount > 0
                ? `${routeCount} workout-combo route${routeCount > 1 ? 's' : ''} generated`
                : 'No nearby unvisited tiles found along the workout corridor — try a different day or move the start point');
            if (routeCount > 0 && routeLayer.getBounds().isValid()) {
                map.fitBounds(routeLayer.getBounds(), { padding: [40, 40] });
            }
            return;
        }
        if (msg.type === 'error') {
            finish(msg.message || 'Workout combo failed');
        }
    };
    explorationWorker.onerror = (err) => {
        finish('Worker error: ' + err.message);
    };

    await awaitRoadlessData(statusEl);
    if (runId !== _runSeq) return;
    statusEl.textContent = 'Generating workout-combo routes…';
    const wind = await getSessionWind();
    if (runId !== _runSeq) return;
    explorationWorker.postMessage({
        runId,
        start: { lat: startLat, lon: startLon },
        end: null,
        distanceKm,
        mode: 'tiles',
        routeType: 'round_trip',
        shape: 'loop',
        coverageData,
        coverageDataSecondary: mode === 'both' ? coverageDataSecondary : null,
        optimizeFor,
        corridorConstraint: { coordinates: coords, maxDetourKm: 1.5 },
        windDirectionDeg: wind ? wind.windDirectionDeg : null,
        windSpeedKph: wind ? wind.windSpeedKph : null,
        unitSystem: window.getUnitSystem(),
    });
}

function renderRoute(route, index) {
    const palette = _paletteFor(route.direction);
    const startPos = startMarker.getLatLng();
    const routeType = document.getElementById('route-type-select').value;
    const coords = [[startPos.lat, startPos.lng]];

    route.waypoints.forEach((wp, i) => {
        coords.push([wp.lat, wp.lon]);
        const marker = L.circleMarker([wp.lat, wp.lon], {
            radius: 6,
            color: palette.light,
            fillColor: palette.light,
            fillOpacity: 0.8,
        }).bindPopup(`${DIRECTION_LABELS[route.direction]} · Waypoint ${i + 1}`);
        waypointMarkers.addLayer(marker);
    });

    // For point-to-point close the preview at the end marker, not back to start.
    if (routeType === 'point_to_point' && endMarker) {
        const endPos = endMarker.getLatLng();
        coords.push([endPos.lat, endPos.lng]);
    } else {
        coords.push([startPos.lat, startPos.lng]);
    }

    const distanceLabel = window.formatDistance ? window.formatDistance(route.stats.distanceKm, 1) : `${route.stats.distanceKm.toFixed(1)} km`;
    const line = L.polyline(coords, {
        color: palette.light,
        weight: 3,
        dashArray: '8, 8',
        opacity: 0.8,
    }).bindPopup(`${routeDirLabel(route)} — ${distanceLabel}`);
    line.on('click', (e) => { L.DomEvent.stopPropagation(e); highlightRoute(route.direction); });
    routeLayer.addLayer(line);
    addArrows(coords, palette.light);
    _phase1Polylines[route.direction] = line;
}

/** Direction label with an explicit shape tag (#489) so riders can see which
 *  shape a route actually got — loop and out-and-back both look like a
 *  "round trip" otherwise, with no way to tell them apart in the UI. */
function routeDirLabel(route) {
    const shapeTag = route.shape && SHAPE_LABELS[route.shape] && route.shape !== 'point_to_point'
        ? ` (${SHAPE_LABELS[route.shape]})` : '';
    return `${DIRECTION_LABELS[route.direction]}${shapeTag}`;
}

/** A grow-mode route's planned result for its Phase-1 card (#638, #639):
 *  {text, title} or null. */
function objectivePlanText(route) {
    const o = route.objective;
    if (!o) return null;
    const A = window.ExploreAchievements;
    if (o.kind === 'ubersquadrat') {
        return {
            text: A.formatUberProgress(o.side, o.planned, o.total, o.zoom),
            title: o.complete ? 'Planned: the preview passes every missing tile of the target square.'
                : `Planned: only ${o.planned} of the square’s ${o.total} missing tiles fit the distance. Raise it to complete the square.`,
        };
    }
    if (o.kind === 'yard' && o.after > o.before) {
        return {
            text: A.formatYardChange(o.before, o.after, o.zoom),
            title: `Planned yard growth${o.bridges ? `, including ${o.bridges} bridge${o.bridges === 1 ? '' : 's'} to another cluster` : ''}. The plotted road route’s card shows the real gain.`,
        };
    }
    return null;
}

/** The badge for a grow-mode objective, as an element (text set safely). */
function objectiveBadge(text, title, complete) {
    const span = document.createElement('span');
    span.className = `badge route-objective-badge ${complete ? 'bg-success-subtle text-success-emphasis' : 'bg-secondary-subtle text-secondary-emphasis'}`;
    span.textContent = text;
    span.title = title;
    return span;
}

function addRouteListItem(route, index, targetDistanceKm, extraLabel = '') {
    const palette = _paletteFor(route.direction);
    const color = palette.base;
    const distanceLabel = window.formatDistance ? window.formatDistance(route.stats.distanceKm, 1) : `${route.stats.distanceKm.toFixed(1)} km`;
    const dir = route.direction;

    const badge = document.createElement('div');
    badge.className = 'route-badge flex-column align-items-start';
    badge.dataset.direction = dir;
    badge.style.gap = '4px';
    badge.innerHTML = `
        <div class="d-flex align-items-center gap-2 w-100">
            <span class="swatch"></span>
            <span class="route-label">${routeDirLabel(route)} · ${distanceLabel}${extraLabel ? ' ' + extraLabel : ''}${route.windLabel ? ' · ' + route.windLabel : ''}</span>
            <button class="btn btn-xs btn-outline-primary ms-auto plot-road-btn" data-direction="${dir}"
                    aria-label="Plot road route for ${DIRECTION_LABELS[dir]}">
                <i class="bi bi-map" aria-hidden="true"></i> Plot road route
            </button>
        </div>
        <div class="route-phase2-info text-muted small d-none" data-direction="${dir}"></div>
    `;
    document.getElementById('route-list').appendChild(badge);
    badge.querySelector('.swatch').style.background = color;
    const plan = objectivePlanText(route);
    if (plan) {
        const info = badge.querySelector('.route-phase2-info');
        info.appendChild(objectiveBadge(plan.text, plan.title, route.objective.complete === true));
        info.classList.remove('d-none');
    }

    badge.addEventListener('click', (e) => {
        if (e.target.closest('.plot-road-btn')) return;
        highlightRoute(dir);
    });
    badge.querySelector('.plot-road-btn').addEventListener('click', () => {
        plotRoadRoute(dir, route, targetDistanceKm, badge);
    });

    return badge;
}

// ── Phase 2: Road routing ────────────────────────────────────────

/**
 * Displace a lat/lon point by `distKm` in the direction of `bearingDeg`.
 * Used to insert padding waypoints that force the router to travel farther.
 */
function displace(lat, lon, distKm, bearingDeg) {
    const R = 6371;
    const d = distKm / R;
    const b = bearingDeg * Math.PI / 180;
    const lat1 = lat * Math.PI / 180;
    const lon1 = lon * Math.PI / 180;
    const lat2 = Math.asin(Math.sin(lat1) * Math.cos(d) + Math.cos(lat1) * Math.sin(d) * Math.cos(b));
    const lon2 = lon1 + Math.atan2(Math.sin(b) * Math.sin(d) * Math.cos(lat1), Math.cos(d) - Math.sin(lat1) * Math.sin(lat2));
    return [lat2 * 180 / Math.PI, lon2 * 180 / Math.PI];
}

// Phase 2 tuning. Every ORS call counts against /api/exploration/route's
// rate limit (20/min) and the ORS daily quota, so each stage gets a small
// fixed number of calls, and one plot as a whole is capped at
// MAX_ROUTE_CALLS (#675): with every stage at its worst case a single plot
// could otherwise blow through the per-minute limit on its own.
const REFINE_TOLERANCE = 0.15;      // ±15% counts as "on target" in match mode
const CAP_SLACK = 0.05;             // cap mode: allow 5% over the cap before trimming
const MAX_TRIM_CALLS = 3;           // cap mode: re-routes spent dropping waypoints
const MAX_MATCH_CALLS = 6;          // match mode: re-routes spent chasing the target
const MAX_PICKUPS = 40;             // near-route tiles added in one pass
// The backend splits anything over ORS's 50-waypoint limit into chunks
// (/api/exploration/route accepts up to 250).
const MAX_ROUTE_WAYPOINTS = 240;
const MAX_SWEEP_ROUNDS = 4;         // cluster-sweep re-route/re-check rounds
const SWEEP_BUDGET = 1.25;          // cluster sweep may grow the route to this × the target, no further
const RETRACE_MAX_FRACTION = 0.15;  // above this share of retraced road, try to fix
const MAX_RETRACE_FIXES = 1;
const MAX_PRUNE_ROUNDS = 3;         // wasted-spur prune re-route rounds
const PRUNE_TROUBLE_KM = 0.4;       // a failed cut batch retries without cuts this close to a lost tile
const MAX_ROUTE_CALLS = 16;         // ORS calls one plot may make in total (#675)
// Calls held back for the cluster sweep (stage 5, a hard rule): the optional
// pre-sweep improvements (stages 2-4) are skipped rather than eat into this.
const SWEEP_CALL_RESERVE = 6;

/**
 * Road-route a Phase-1 waypoint list and improve it. Returns
 * {route, message, stats} — route is the ORS result (or null on failure,
 * with message saying why).
 *
 * `opts.mode` decides what the distance target means:
 *   - 'cap'    (round trips): targetKm is a ceiling. The route is trimmed
 *              (lowest-value waypoint first) until it fits, but never padded
 *              — padding used to fill the target with straight-out detours
 *              through already-claimed roads, and ignored any drawn area.
 *   - 'match'  (wild point-to-point): aim for targetKm ±15%, adding leftover
 *              Phase-1 pockets at their cheapest position (and, last resort,
 *              a padding point, clamped into the drawn area).
 *   - 'direct' (not-wild point-to-point, #540): route as-is.
 *
 * Then, except in 'direct' mode:
 *   - pickup pass: unclaimed tiles within about a block of the real road
 *     route are added as detour waypoints when they're cheap enough, kept
 *     only if the re-route actually claims more tiles within the cap.
 *   - per-stop check: stops whose detour claims no tile the rest of the
 *     route doesn't (dead-end stubs into claimed ground, missed snaps) are
 *     dropped in one re-route.
 *   - retrace check (skipped when opts.allowRetrace, i.e. out-and-back
 *     shape): if too much of the route rides the same road twice, drop the
 *     waypoint at the tip of the worst spur and keep the result if it's
 *     cleaner without costing much tiles-per-km.
 *
 * The whole run makes at most `opts.callBudget` (default MAX_ROUTE_CALLS)
 * router calls. Stages 2-4 only run while SWEEP_CALL_RESERVE calls are left
 * for the sweep; when the budget runs out the best route so far is returned
 * with stats.budgetLimited set, so the card can say refinement stopped early.
 */
async function refineRoute(baseWaypoints, opts) {
    const R = window.ExploreRefine;
    const {
        targetKm, mode = 'cap', surfacePref, candidates: candidateList = [], dirBearing = 45,
        roadFilters = {}, fenceBounds = null, areaBounds = null, baseMeta = null, grids = [],
        allowRetrace = false, callBudget = MAX_ROUTE_CALLS,
    } = opts;

    let waypoints = baseWaypoints.map(w => [...w]); // deep copy
    // Parallel to waypoints.slice(1, -1): {tiles, padding?, pickup?}.
    let meta = baseMeta ? baseMeta.map(m => ({ ...m })) : waypoints.slice(1, -1).map(() => ({ tiles: 1 }));
    const candidates = candidateList.slice();
    const stats = {
        calls: 0, trimmed: 0, pickupsAdded: 0, uselessDropped: 0, retraceFixed: false, retraceFraction: null,
        sweepAdded: 0, sweepUnreachable: 0, sweepRemaining: 0, sweepCapped: false, sweepOverBudget: false, spursPruned: 0, finalPickupsAdded: 0, rowPickups: 0,
        budgetLimited: false,
    };

    // Build OSRM exclude list from road filter checkboxes (#411).
    const excludeClasses = [];
    if (roadFilters.noMotorways) excludeClasses.push('motorway', 'trunk');
    if (roadFilters.noUnpaved)   excludeClasses.push('ferry');   // OSRM doesn't natively exclude unpaved; handled via surface pref

    // The specific reason a call failed, so callers can tell "ORS isn't
    // configured" apart from "rate limited" or "no routable path".
    class RouteError extends Error {}
    // The per-plot call budget ran out: keep the best route so far.
    class BudgetError extends RouteError {}
    const routeOnce = async (wps) => {
        if (stats.calls >= callBudget) {
            stats.budgetLimited = true;
            throw new BudgetError('Routing budget reached');
        }
        stats.calls++;
        let res;
        try {
            res = await api.getExplorationRoute({
                waypoints: wps,
                surfacePreference: roadFilters.noUnpaved ? 'paved' : surfacePref,
                exclude: excludeClasses.length ? excludeClasses.join(',') : undefined,
                bounds: fenceBounds || undefined,
            });
        } catch (err) {
            throw new RouteError((err && err.message) || null);
        }
        if (!res || res.status !== 'success') throw new RouteError((res && res.message) || null);
        return res;
    };
    const tilesOf = (res) => (grids.length ? R.countNewTiles(res.coordinates, grids) : 0);
    // Waypoint index -> not a mandatory stop (#638), which no stage drops.
    const notMandatory = (i) => !(meta[i - 1] && meta[i - 1].mandatory);
    // Optional pre-sweep stages may spend `n` more calls only if that still
    // leaves the sweep its reserve.
    const canSpendOptional = (n = 1) => {
        if (stats.calls + n <= callBudget - SWEEP_CALL_RESERVE) return true;
        stats.budgetLimited = true;
        return false;
    };
    // Cluster tiles found unreachable by the sweep (stage 5).
    const unreachable = new Set();
    const sweeps = grids.length > 0 && mode !== 'direct';
    const finishSweepStats = () => {
        if (!sweeps || !result) return;
        stats.sweepUnreachable = unreachable.size;
        stats.sweepRemaining = R.clusterSweepTargets(result.coordinates, grids, { bounds: areaBounds, exclude: unreachable }).length;
    };

    let result;
    try {
        result = await routeOnce(waypoints);

        // ── Stage 1: fit the distance target ──
        if (mode === 'cap') {
            const capKm = targetKm * (1 + CAP_SLACK);
            for (let i = 0; i < MAX_TRIM_CALLS && result.distance_km > capKm; i++) {
                // Drop as many low-value waypoints as the measured
                // road/straight-line ratio says it takes to fit, so one
                // re-route can close a big overshoot instead of one
                // waypoint per call.
                const roadRatio = result.distance_km / Math.max(R.pathKm(waypoints), 0.1);
                let dropped = 0;
                do {
                    const drop = R.chooseDropIndex(waypoints, meta);
                    if (drop === -1) break;
                    waypoints.splice(drop, 1);
                    meta.splice(drop - 1, 1);
                    dropped++;
                } while (R.pathKm(waypoints) * roadRatio > capKm);
                if (dropped === 0) break;
                stats.trimmed += dropped;
                result = await routeOnce(waypoints);
            }
        } else if (mode === 'match') {
            for (let i = 0; i < MAX_MATCH_CALLS; i++) {
                const ratio = result.distance_km / targetKm;
                if (Math.abs(ratio - 1) <= REFINE_TOLERANCE) break;
                if (ratio > 1 + REFINE_TOLERANCE) {
                    const drop = R.chooseDropIndex(waypoints, meta);
                    if (drop === -1) break;
                    waypoints.splice(drop, 1);
                    meta.splice(drop - 1, 1);
                } else if (candidates.length > 0) {
                    // Leftover Phase-1 pocket, at the leg where it adds the
                    // least distance (it used to be tacked onto the end of
                    // the list wherever it was, causing zig-zags).
                    const next = candidates.shift();
                    const wp = [next.lat, next.lon];
                    const { index } = R.cheapestInsertion(waypoints, wp);
                    waypoints.splice(index, 0, wp);
                    meta.splice(index - 1, 0, { tiles: next.tiles || 1 });
                } else {
                    // Last resort: a padding point pushed out along the
                    // quadrant bearing, kept inside any drawn area.
                    const deficitKm = (targetKm - result.distance_km) / 2;
                    const start = waypoints[0];
                    let padPt = displace(start[0], start[1], deficitKm, dirBearing);
                    if (areaBounds) padPt = R.clampToBounds(padPt, areaBounds);
                    const { index } = R.cheapestInsertion(waypoints, padPt);
                    waypoints.splice(index, 0, padPt);
                    meta.splice(index - 1, 0, { tiles: 0, padding: true });
                }
                result = await routeOnce(waypoints);
            }
            // #526 — don't hand back a route that's a small fraction of the
            // requested distance when the rider explicitly asked to go long.
            if (result.distance_km / targetKm < 1 - REFINE_TOLERANCE) {
                return { route: null, message: `Route came back far short of ${targetDistancePhrase(targetKm)}`, stats };
            }
        }

        if (mode === 'direct') return { route: result, message: null, stats };

        const ceilingKm = targetKm * (mode === 'cap' ? 1 + CAP_SLACK : 1 + REFINE_TOLERANCE);

        // ── Stage 2: pick up unclaimed tiles just off the route ──
        if (grids.length) {
            const pickups = R.findPickups(result.coordinates, grids, { bounds: areaBounds });
            const room = Math.min(MAX_PICKUPS, MAX_ROUTE_WAYPOINTS - waypoints.length);
            let budget = ceilingKm - result.distance_km;
            const chosen = [];
            for (const pk of pickups) {
                if (chosen.length >= room) break;
                if (pk.detourKm > budget) continue;
                chosen.push(pk);
                budget -= pk.detourKm;
            }
            // Try all chosen pickups; if that overshoots the cap, retry once
            // with the better half.
            for (const subset of [chosen, chosen.slice(0, Math.floor(chosen.length / 2))]) {
                if (subset.length === 0 || !canSpendOptional()) break;
                const ins = R.insertPickups(result.coordinates, waypoints, meta, subset);
                const trial = await routeOnce(ins.waypoints);
                if (trial.distance_km <= ceilingKm && tilesOf(trial) > tilesOf(result)) {
                    waypoints = ins.waypoints;
                    meta = ins.meta;
                    result = trial;
                    stats.pickupsAdded = subset.length;
                    break;
                }
                if (trial.distance_km <= ceilingKm) break; // fit, but didn't help — halving won't either
            }
        }

        // ── Stage 3: drop stops whose detour claims nothing ──
        // A stop the router reaches via a dead end that ends in claimed
        // ground (or whose snap missed its tile) is pure overhead. Drop all
        // such stops in one re-route; keep the result only if it's shorter
        // and loses at most one tile (span attribution is approximate).
        if (grids.length) {
            const useless = R.uselessStops(result.coordinates, waypoints, grids).filter(notMandatory);
            if (useless.length > 0 && canSpendOptional()) {
                const drop = new Set(useless);
                const trialWps = waypoints.filter((_, i) => !drop.has(i));
                const trialMeta = meta.filter((_, i) => !drop.has(i + 1));
                const trial = await routeOnce(trialWps);
                if (trial.distance_km < result.distance_km && tilesOf(trial) >= tilesOf(result) - 1) {
                    waypoints = trialWps;
                    meta = trialMeta;
                    result = trial;
                    stats.uselessDropped = useless.length;
                }
            }
        }

        // ── Stage 4: retrace check ──
        let retrace = R.analyzeRetrace(result.coordinates, waypoints);
        stats.retraceFraction = retrace.fraction;
        if (!allowRetrace) {
            for (let i = 0; i < MAX_RETRACE_FIXES; i++) {
                if (retrace.fraction <= RETRACE_MAX_FRACTION || retrace.worstWaypoint === -1) break;
                if (!notMandatory(retrace.worstWaypoint)) break;
                if (!canSpendOptional()) break;
                const w = retrace.worstWaypoint;
                const trialWps = [...waypoints.slice(0, w), ...waypoints.slice(w + 1)];
                const trial = await routeOnce(trialWps);
                const trialRetrace = R.analyzeRetrace(trial.coordinates, trialWps);
                const rate = (res) => tilesOf(res) / Math.max(res.distance_km, 0.1);
                const cleaner = trialRetrace.fraction < retrace.fraction - 0.03;
                const keepsValue = !grids.length || rate(trial) >= rate(result) * 0.9;
                if (!(cleaner && keepsValue)) break;
                waypoints = trialWps;
                meta.splice(w - 1, 1);
                result = trial;
                retrace = trialRetrace;
                stats.retraceFixed = true;
                stats.retraceFraction = retrace.fraction;
            }
        }

        // ── Stage 5: cluster sweep — a hard rule, so it runs last ──
        // Never leave an unclaimed tile that's edge-adjacent to the route
        // and part of a cluster, unless it's at the boundary/horizon (see
        // ExploreRefine.clusterSweepTargets). Once the route touches a
        // cluster that means sweeping all of it. The sweep may run past the
        // distance target, but only up to SWEEP_BUDGET × target: clusters are
        // taken whole, best tiles-per-km first, until the budget is spent.
        // Without a budget a dense patchwork cascades (each sweep detour
        // touches new clusters) — a 24.9 mi request came back at 102 mi.
        // Clusters left out are reported as "cluster tiles left". Each round
        // re-routes with the targets added and re-checks the real road route;
        // a tile still unclaimed after two attempts has no road the router
        // can reach and is reported as unreachable.
        if (sweeps) {
            const attempts = new Map();
            const targetsNow = () => R.clusterSweepTargets(result.coordinates, grids, { bounds: areaBounds, exclude: unreachable });
            const budgetKm = targetKm * SWEEP_BUDGET;
            for (let round = 0; round < MAX_SWEEP_ROUNDS; round++) {
                const fresh = [];
                for (const t of targetsNow()) {
                    const k = `${t.zoom}:${t.x},${t.y}`;
                    if ((attempts.get(k) || 0) >= 2) { unreachable.add(k); continue; }
                    fresh.push(t);
                }
                if (fresh.length === 0) break;
                const room = MAX_ROUTE_WAYPOINTS - waypoints.length;
                if (room <= 0) { stats.sweepCapped = true; break; }
                const roadRatio = result.distance_km / Math.max(R.pathKm(waypoints), 0.1);
                const { batch, skippedTiles } = R.budgetSweepBatch(waypoints, fresh, { budgetKm, roadRatio, room });
                if (skippedTiles > 0) stats.sweepOverBudget = true;
                if (batch.length === 0) break;
                // The estimate is straight-line; if the real route overshoots
                // the budget, retry once with the better half of the clusters.
                let accepted = false;
                for (const sub of [batch, batch.slice(0, Math.ceil(batch.length / 2))]) {
                    const ins = R.insertSweepTargets(waypoints, meta, sub);
                    const trial = await routeOnce(ins.waypoints);
                    if (tilesOf(trial) < tilesOf(result)) break; // re-route lost ground — keep what we have
                    if (trial.distance_km > budgetKm * (1 + CAP_SLACK)) { stats.sweepOverBudget = true; continue; }
                    for (const t of sub) {
                        const k = `${t.zoom}:${t.x},${t.y}`;
                        attempts.set(k, (attempts.get(k) || 0) + 1);
                    }
                    waypoints = ins.waypoints;
                    meta = ins.meta;
                    result = trial;
                    stats.sweepAdded += sub.length;
                    accepted = true;
                    break;
                }
                if (!accepted) break;
            }
            // A re-route is kept only if it's shorter, loses no tile and
            // reopens no cluster tile.
            const keeps = (trial) => {
                const before = targetsNow().length;
                const after = R.clusterSweepTargets(trial.coordinates, grids, { bounds: areaBounds, exclude: unreachable }).length;
                return trial.distance_km < result.distance_km && after <= before && tilesOf(trial) >= tilesOf(result);
            };
            // Centres of tiles a trial lost, or of cluster tiles it newly
            // left open — where a cut went wrong.
            const troubleSpots = (trial) => {
                const spots = [];
                const centre = (x, y, z) => { const b = R.tileBounds(x, y, z); return [(b[0] + b[2]) / 2, (b[1] + b[3]) / 2]; };
                for (const g of grids) {
                    const kept = R.newTilesCrossed(trial.coordinates, g);
                    for (const k of R.newTilesCrossed(result.coordinates, g)) {
                        if (!kept.has(k)) { const [x, y] = k.split(',').map(Number); spots.push(centre(x, y, g.zoom)); }
                    }
                }
                const open = new Set(targetsNow().map(t => `${t.zoom}:${t.x},${t.y}`));
                for (const t of R.clusterSweepTargets(trial.coordinates, grids, { bounds: areaBounds, exclude: unreachable })) {
                    if (!open.has(`${t.zoom}:${t.x},${t.y}`)) spots.push(centre(t.x, t.y, t.zoom));
                }
                return spots;
            };
            // Sweep stops whose road snap landed elsewhere claim nothing.
            // Drop them.
            const useless = R.uselessStops(result.coordinates, waypoints, grids).filter(notMandatory);
            if (useless.length > 0) {
                const drop = new Set(useless);
                const trialWps = waypoints.filter((_, i) => !drop.has(i));
                const trial = await routeOnce(trialWps);
                if (keeps(trial)) {
                    waypoints = trialWps;
                    meta = meta.filter((_, i) => !drop.has(i + 1));
                    result = trial;
                }
            }
            // ── Stage 6: cut off pigtails ──
            // A spur is a stub or lollipop ridden out and straight back. One
            // that claims no tile the rest of the route doesn't is pure
            // overhead. Replace its stops with an anchor where it leaves the
            // route, so only the excursion disappears. Cutting can expose
            // more wasted spurs, so this repeats for a few rounds. Re-routing
            // can shift roads near a cut, so one bad cut can lose a tile. When
            // that happens, retry without the cuts near the trouble instead of
            // throwing the whole batch away.
            const prunePigtails = async (rounds) => {
                for (let round = 0; round < rounds; round++) {
                    let plan = R.planSpurPrune(result.coordinates, waypoints, grids);
                    let done = false;
                    for (let attempt = 0; attempt < 2 && plan.length > 0; attempt++) {
                        const cut = R.applySpurPrune(waypoints, meta, plan);
                        const trial = await routeOnce(cut.waypoints);
                        if (keeps(trial)) {
                            waypoints = cut.waypoints;
                            meta = cut.meta;
                            result = trial;
                            stats.spursPruned += plan.length;
                            done = true;
                            break;
                        }
                        const spots = troubleSpots(trial);
                        const near = (p) => spots.some(s => R.haversineKm(p, s) < PRUNE_TROUBLE_KM);
                        plan = plan.filter(e => !near(e.base) && !e.waypoints.some(w => near(waypoints[w])));
                    }
                    if (!done) break;
                }
            };
            await prunePigtails(MAX_PRUNE_ROUNDS);
            // ── Stage 7: spend what's left of the budget on nearby tiles ──
            // Stage 2's pickups ran against the tight pre-sweep route. The
            // sweep and the pigtail cut reshape it and usually free some
            // distance, so look again for unclaimed tiles about a block off
            // the final route (a tile on the next street over) and add the
            // cheapest ones that fit the sweep budget. Keep the re-route only
            // if it claims more tiles and still fits.
            // Runs of tiles along the next street over come first: shifting a
            // stretch over one street costs one jog out and back for the
            // whole run. Then single tiles, as in stage 2.
            let spare = budgetKm - result.distance_km;
            const room = () => Math.min(MAX_PICKUPS, MAX_ROUTE_WAYPOINTS - waypoints.length);
            const chosen = [];
            const taken = new Set();
            for (const run of R.findRowPickups(result.coordinates, grids, { bounds: areaBounds })) {
                if (chosen.length + run.points.length > room() || run.detourKm > spare) continue;
                run.points.forEach(([lat, lon]) => chosen.push({ lat, lon, value: run.tiles.length / run.points.length }));
                run.tiles.forEach(([x, y]) => taken.add(`${run.zoom}:${x},${y}`));
                spare -= run.detourKm;
                stats.rowPickups++;
            }
            for (const pk of R.findPickups(result.coordinates, grids, { bounds: areaBounds })) {
                if (chosen.length >= room()) break;
                if (taken.has(`${pk.zoom}:${pk.x},${pk.y}`) || pk.detourKm > spare) continue;
                chosen.push(pk);
                spare -= pk.detourKm;
            }
            for (const subset of [chosen, chosen.slice(0, Math.floor(chosen.length / 2))]) {
                if (subset.length === 0) break;
                const ins = R.insertPickups(result.coordinates, waypoints, meta, subset);
                const trial = await routeOnce(ins.waypoints);
                if (trial.distance_km <= budgetKm * (1 + CAP_SLACK) && tilesOf(trial) > tilesOf(result)) {
                    waypoints = ins.waypoints;
                    meta = ins.meta;
                    result = trial;
                    stats.finalPickupsAdded = subset.length;
                    break;
                }
            }
            // A pickup whose snap lands on a dead end outside its tile is a
            // fresh pigtail; one more cut pass cleans those up.
            if (stats.finalPickupsAdded > 0) await prunePigtails(1);
            finishSweepStats();
        }
    } catch (err) {
        if (err instanceof RouteError) {
            // A later-stage improvement call failing (or the call budget
            // running out) shouldn't throw away a good route we already have.
            if (result) {
                finishSweepStats();
                return { route: result, message: null, stats };
            }
            return { route: null, message: err.message, stats };
        }
        throw err;
    }

    return { route: result, message: null, stats };
}

/** Bearing (degrees) from the start toward the quadrant centre. */
const QUADRANT_BEARING = { NE: 45, SE: 135, SW: 225, NW: 315 };

/**
 * Ask the backend which tiles a route's real road-route coordinates
 * actually cross that aren't already covered (#493 follow-up). Derived
 * straight from the routed polyline rather than a pre-planned candidate
 * list, so detours added purely to hit a distance target still count.
 * Returns null (not []) on failure so callers can distinguish "verified,
 * claims nothing" from "couldn't verify" and fall back to leaving the
 * Phase-1 preview alone rather than wrongly clearing it on a network hiccup.
 */
async function findNewTilesForRoute(coordinates) {
    try {
        const res = await api.findNewTiles({ coordinates });
        return (res && res.status === 'success') ? flattenNewTilesByZoom(res.newTilesByZoom) : null;
    } catch (e) {
        return null;
    }
}

/** Flatten a {zoom, tiles: [{x, y}]}[] list into a flat [{x, y, zoom}] list. */
function flattenNewTilesByZoom(newTilesByZoom) {
    const out = [];
    for (const { zoom, tiles } of newTilesByZoom || []) {
        for (const { x, y } of tiles) out.push({ x, y, zoom });
    }
    return out;
}

// #585 — mirrors GRID_LABELS in exploration-worker.js (a separate Worker
// scope, so not directly shareable) and the legend in templates/explore.html.
const TILE_ZOOM_LABELS = { 14: 'squadrat', 17: 'squadratinho' };

/**
 * Format a flat [{x, y, zoom}] claimed-tile list as a per-granularity count
 * ("3 squadrats · 9 squadratinhos") instead of a single opaque total — a
 * squadrat (~1.2 km²) and a squadratinho (~0.15 km²) represent very
 * different amounts of new ground, so collapsing them loses information
 * the backend already computed (#585).
 */
function formatTileBreakdown(claimed) {
    if (claimed == null) return '';
    if (claimed.length === 0) return '· 0 new tiles';
    const countByZoom = new Map();
    for (const t of claimed) countByZoom.set(t.zoom, (countByZoom.get(t.zoom) || 0) + 1);
    const parts = [...countByZoom.entries()]
        .sort((a, b) => a[0] - b[0])
        .map(([zoom, count]) => {
            const label = TILE_ZOOM_LABELS[zoom] || `zoom-${zoom} tile`;
            return `${count} ${label}${count === 1 ? '' : 's'}`;
        });
    return `· ${parts.join(' · ')}`;
}

/**
 * #640 — append a plotted route's yard / übersquadrat gain to its card's
 * title line ("+57 yard · über 18→19"), for the zooms the grid toggle
 * shows. Only plotted cards get one: the gain comes from the routed
 * geometry's claimed tiles, measured by the server against the full ride
 * history (the client's coverage is clipped to the fetched boxes, so a
 * yard computed here would be wrong near their edges). Phase-1 previews
 * show nothing rather than an estimate. Runs after the card is drawn;
 * shows nothing when nothing grows or the request fails, and a re-plot
 * (which rewrites the label) makes a late answer drop itself.
 */
async function showAchievementDelta(labelEl, claimed, { skip = null, onDelta = null } = {}) {
    const token = String((parseInt(labelEl.dataset.achievementSeq || '0', 10) || 0) + 1);
    labelEl.dataset.achievementSeq = token;
    const labelText = labelEl.textContent;
    const mode = getCoverageMode();
    const zooms = mode === 'both' ? [14, 17] : [parseInt(mode, 10)];
    const tiles = claimed.filter(t => zooms.includes(t.zoom));
    if (!tiles.length) return;
    let res;
    try {
        res = await api.getAchievementDelta(tiles);
    } catch (e) {
        return;
    }
    if (labelEl.dataset.achievementSeq !== token || labelEl.textContent !== labelText) return;
    if (!res || res.status !== 'success') return;
    if (onDelta) onDelta(res.achievementDelta || {});
    const delta = window.ExploreAchievements.formatDelta(res.achievementDelta, zooms, skip);
    if (!delta) return;
    const span = document.createElement('span');
    span.className = 'route-achievement';
    span.title = delta.title;
    span.textContent = ` · ${delta.text}`;
    labelEl.appendChild(span);
}

async function plotRoadRoute(direction, route, targetDistanceKm, badgeEl) {
    // Phase 2 can take a dozen ORS calls. If the rider regenerates meanwhile,
    // this run's result must not be drawn into the new run's layers, and an
    // unexpected error must not leave the button stuck on "Routing…".
    const runId = _runSeq;
    try {
        await plotRoadRouteRun(direction, route, targetDistanceKm, badgeEl, runId);
    } catch (e) {
        console.error('Road routing failed:', e);
        if (runId !== _runSeq) return;
        const plotBtn = badgeEl.querySelector('.plot-road-btn');
        const infoEl = badgeEl.querySelector('.route-phase2-info');
        if (infoEl) infoEl.textContent = `Road routing failed: ${e.message || e}`;
        if (plotBtn) {
            plotBtn.disabled = false;
            plotBtn.innerHTML = '<i class="bi bi-map" aria-hidden="true"></i> Plot road route';
        }
    }
}

async function plotRoadRouteRun(direction, route, targetDistanceKm, badgeEl, runId) {
    const plotBtn = badgeEl.querySelector('.plot-road-btn');
    const infoEl = badgeEl.querySelector('.route-phase2-info');
    if (!startMarker) throw new Error('Set a start point first');

    plotBtn.disabled = true;
    plotBtn.innerHTML = '<span class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span> Routing…';
    infoEl.textContent = 'Calling road routing service…';
    infoEl.classList.remove('d-none');

    const startPos = startMarker.getLatLng();
    const surfacePref = document.getElementById('surface-preference-select').value;
    const bearing = QUADRANT_BEARING[direction] || 45;

    // Collect road filter state (#411).
    // #575: "Avoid traffic" was removed, not fixed — ORS's Directions API
    // has no traffic-avoidance concept in avoid_features (only highways,
    // tollways, ferries, fords, steps), so there was never a way to honor
    // it. roadFilters.avoidTraffic was read here but never consumed by
    // refineRoute() below or anywhere else.
    const roadFilters = {
        noMotorways: document.getElementById('filter-no-motorways')?.checked || false,
        noUnpaved:   document.getElementById('filter-no-unpaved')?.checked   || false,
    };

    const isPtp = route.shape === 'point_to_point' && !!endMarker;
    const endPos = isPtp ? endMarker.getLatLng() : startPos;

    // A round trip with no stops would route start→start: a 0.0 mi "route".
    // The worker no longer emits these, but a cached older result can.
    if (!isPtp && (!route.waypoints || route.waypoints.length === 0)) {
        infoEl.textContent = 'No unclaimed tiles in this direction were worth the ride — regenerate, or try a longer distance.';
        plotBtn.disabled = false;
        plotBtn.innerHTML = '<i class="bi bi-map" aria-hidden="true"></i> Plot road route';
        return;
    }
    const baseWaypoints = [
        [startPos.lat, startPos.lng],
        ...route.waypoints.map(wp => [wp.lat, wp.lon]),
        [endPos.lat, endPos.lng],
    ];

    const candidates = (_phase1Candidates[direction] || []).slice();
    // Tile value of each Phase-1 waypoint (parallel to baseWaypoints'
    // inner points), so trimming drops the least valuable one first.
    // Mandatory stops (a grow-übersquadrat square's missing tiles, #638)
    // are never trimmed to fit the distance.
    const baseMeta = route.waypoints.map(wp => ({
        tiles: typeof wp.tiles === 'number' ? wp.tiles : 1,
        ...(wp.mandatory ? { mandatory: true } : {}),
    }));

    // Rider-drawn area: when start (and end) are inside it, the backend
    // fences the road route inside it; pickups and any padding stay inside
    // it either way.
    const R = window.ExploreRefine;
    const areaBounds = selectedArea;
    const fenceBounds = areaBounds &&
        R.pointInBounds([startPos.lat, startPos.lng], areaBounds) &&
        R.pointInBounds([endPos.lat, endPos.lng], areaBounds) ? areaBounds : null;

    // Coverage grids for counting/collecting new tiles along the real route.
    const grids = [coverageData, getCoverageMode() === 'both' ? coverageDataSecondary : null]
        .filter(Boolean)
        .map(c => R.makeGrid(c));
    const commonOpts = {
        surfacePref, candidates, dirBearing: bearing, roadFilters,
        fenceBounds, areaBounds, baseMeta, grids,
        // An explicit out-and-back request retraces on purpose.
        allowRetrace: route.shape === 'out_and_back',
    };

    // #540 — a not-wild point-to-point request (target close to the
    // efficient origin->destination distance) shouldn't be forced to hit
    // the requested distance with padding detours; accept whatever the base
    // waypoints route to.
    const ptpWild = !isPtp || _ptpEfficientKm == null || targetDistanceKm > _ptpEfficientKm * PTP_WILD_MULTIPLIER;
    const skipExpansion = isPtp && !ptpWild;

    // One route per direction. (There used to be a short −15% / long +15%
    // pair, but the cluster sweep overrides the distance cap, so both
    // converged on the same swept route while doubling ORS calls.) Round
    // trips treat the target as a ceiling for the Phase-1 stops ('cap'); a
    // wild point-to-point aims for it ('match').
    const mode = skipExpansion ? 'direct' : (isPtp ? 'match' : 'cap');
    infoEl.textContent = skipExpansion ? 'Routing efficient point-to-point route…' : 'Routing and sweeping nearby clusters…';
    const outcome = await refineRoute(baseWaypoints, { ...commonOpts, targetKm: targetDistanceKm, mode });
    if (runId !== _runSeq) return; // regenerated meanwhile: don't draw into the new run
    const routeResult = outcome.route;
    const sweepStats = outcome.stats || {};

    if (!routeResult) {
        // Prefer the backend's specific reason (e.g. "Road routing is not
        // configured (ORS_API_KEY missing)", a rate-limit message, or "no
        // routable path near waypoints") over a generic "unavailable" —
        // that generic message previously showed even when ORS was
        // correctly configured but a different request-specific error
        // occurred, misleading users into thinking it wasn't set up.
        const errMsg = roadFilters.noMotorways || roadFilters.noUnpaved
            ? 'No route found with current road filters — try relaxing exclusions'
            : (outcome.message || 'Road routing unavailable');
        if (typeof showToast === 'function') showToast(errMsg, 'warning');
        infoEl.textContent = errMsg;
        plotBtn.disabled = false;
        plotBtn.innerHTML = '<i class="bi bi-map" aria-hidden="true"></i> Plot road route';
        return;
    }

    // Remove old phase-1 dashed preview.
    if (_phase1Polylines[direction]) {
        routeLayer.removeLayer(_phase1Polylines[direction]);
        delete _phase1Polylines[direction];
    }
    if (_phase2Polylines[direction]) {
        _phase2Polylines[direction].forEach(line => routeLayer.removeLayer(line));
        delete _phase2Polylines[direction];
    }

    // Render the route in the direction's base colour (#409).
    const palette = _paletteFor(direction);
    const latlngs = routeResult.coordinates.map(([lat, lon]) => [lat, lon]);
    const routeLine = L.polyline(latlngs, { color: palette.base, weight: 4, opacity: 1.0 });
    const distLabel = window.formatDistance ? window.formatDistance(routeResult.distance_km, 1) : `${routeResult.distance_km} km`;
    // #540: skipExpansion means this is the direct efficient route.
    routeLine.bindPopup(`${DIRECTION_LABELS[direction]}${skipExpansion ? ' Direct' : ''} — ${distLabel}, ${routeResult.duration_min} min`);
    routeLine.on('click', (e) => { L.DomEvent.stopPropagation(e); highlightRoute(direction); });
    routeLayer.addLayer(routeLine);
    addArrows(latlngs, palette.base);
    _phase2Polylines[direction] = [routeLine];

    // #493 — the Phase-1 green highlight is only a speculative claim (a
    // straight-line "corner" the router was aimed at). The real road route
    // can snap away from that corner entirely, or pick up a detour added
    // purely to hit the distance target (refineRoute), so checking only the
    // planned corners under-reports what the route actually claims. Derive
    // new tiles straight from the real road-route coordinates.
    const claimed = await findNewTilesForRoute(routeResult.coordinates);
    if (runId !== _runSeq) return;
    const verified = claimed !== null;

    // Replace the Phase-1 highlight for this direction with ground truth.
    if (verified) {
        const byZoom = new Map();
        for (const t of claimed) {
            if (!byZoom.has(t.zoom)) byZoom.set(t.zoom, []);
            byZoom.get(t.zoom).push({ x: t.x, y: t.y });
        }
        renderNewTiles([...byZoom.entries()].map(([zoom, tiles]) => ({ zoom, tiles })), direction, 'claimed');
    }

    function routeRow() {
        const sb = routeResult.surface_breakdown || {};
        const surfText = (sb.paved_pct != null)
            ? `${sb.paved_pct}% paved · ${sb.unpaved_pct}% unpaved · ${sb.unknown_pct}% unknown`
            : '';
        const tilesText = formatTileBreakdown(claimed);
        // #452: distinguish a route that efficiently covers new tiles both
        // ways from one where ORS genuinely found no alternate road for the
        // return leg — both look identical on the map/card otherwise.
        const outAndBackBadge = routeResult.is_out_and_back
            ? '<span class="badge bg-secondary-subtle text-secondary-emphasis" title="No alternate road found nearby for the return leg">Out-and-back</span>'
            : '';
        // #540: when skipExpansion fired, this result is the efficient direct
        // route, not a distance-matched one — flag the mismatch instead of
        // silently showing a distance that doesn't match the target.
        const directBadge = skipExpansion
            ? `<span class="badge bg-secondary-subtle text-secondary-emphasis" title="Origin and destination are already ${distLabel} apart by road — showing the efficient route instead of padding to ${targetDistancePhrase(targetDistanceKm)}.">Direct route</span>`
            : '';
        // Round trips no longer pad to the target: say so when the efficient
        // route is well under it, rather than leaving the rider guessing.
        const underTargetBadge = (!isPtp && routeResult.distance_km < targetDistanceKm * 0.85)
            ? `<span class="badge bg-secondary-subtle text-secondary-emphasis" title="No more unclaimed tiles in range were worth the extra distance — this is the efficient version, not padded to ${targetDistancePhrase(targetDistanceKm)}.">Under target</span>`
            : '';
        const outsideFrac = areaBounds ? window.ExploreRefine.fractionOutsideBounds(routeResult.coordinates, areaBounds) : 0;
        const outsideBadge = (areaBounds && (outsideFrac > 0.02 || routeResult.bounds_enforced === false))
            ? `<span class="badge bg-warning-subtle text-warning-emphasis" title="${fenceBounds ? 'The road router could not keep this route fully inside the drawn area.' : 'The start or end point is outside the drawn area, so the route has to leave it.'}">Leaves area</span>`
            : '';
        // Cluster sweep outcome (refineRoute stage 5).
        const sweepBadges = [];
        if (sweepStats.sweepAdded > 0) {
            sweepBadges.push(`<span class="badge bg-success-subtle text-success-emphasis" title="Unclaimed clusters the route touched were swept completely, which can take it up to 25% past ${targetDistancePhrase(targetDistanceKm)}.">Clusters swept</span>`);
        }
        if (sweepStats.sweepUnreachable > 0) {
            sweepBadges.push(`<span class="badge bg-secondary-subtle text-secondary-emphasis" title="No road the router can use enters these cluster tiles.">${sweepStats.sweepUnreachable} unreachable</span>`);
        }
        if (sweepStats.sweepRemaining > 0) {
            const why = sweepStats.sweepOverBudget
                ? `Sweeping the rest would take the route more than 25% past ${targetDistancePhrase(targetDistanceKm)}. Raise the distance to sweep them.`
                : sweepStats.sweepCapped
                    ? 'Hit the route waypoint limit before every touched cluster could be swept.'
                    : sweepStats.budgetLimited
                        ? 'The road-routing budget for one plot ran out before every touched cluster could be swept.'
                        : 'Some cluster tiles next to the route are still unclaimed after re-routing.';
            sweepBadges.push(`<span class="badge bg-warning-subtle text-warning-emphasis" title="${why}">${sweepStats.sweepRemaining} cluster tiles left</span>`);
        }
        // #675: refinement stopped early to stay within the per-plot ORS
        // call budget (the endpoint allows 20 calls a minute).
        // #638: how much of the target square the real road route claims.
        let objectiveHtml = '';
        const o = route.objective;
        if (o && o.kind === 'ubersquadrat' && claimed) {
            const missing = new Set(o.missing.map(([x, y]) => `${x},${y}`));
            const nowHave = new Set(Object.keys((objectiveCoverage(o.zoom) || {}).visited || {}));
            let covered = 0;
            for (const k of missing) if (nowHave.has(k)) covered++;
            for (const t of claimed) if (t.zoom === o.zoom && missing.delete(`${t.x},${t.y}`) && !nowHave.has(`${t.x},${t.y}`)) covered++;
            objectiveHtml = objectiveBadge(
                window.ExploreAchievements.formatUberProgress(o.side, covered, o.total, o.zoom),
                'Missing tiles of the target square that this road route crosses.',
                covered >= o.total,
            ).outerHTML;
        }
        const budgetBadge = sweepStats.budgetLimited
            ? `<span class="badge bg-secondary-subtle text-secondary-emphasis" title="Refinement stopped after ${sweepStats.calls} road-routing calls to stay under the routing service's rate limit, so this route may be a little less polished.">Routing budget reached</span>`
            : '';
        return `
            <div class="d-flex align-items-center gap-2 flex-wrap mt-4px">
                <span class="text-muted small">Route: ${distLabel} · ${routeResult.duration_min} min
                    ${surfText ? `· ${surfText}` : ''} ${tilesText}</span>
                ${objectiveHtml}
                ${outAndBackBadge}
                ${directBadge}
                ${underTargetBadge}
                ${sweepBadges.join('')}
                ${budgetBadge}
                ${outsideBadge}
                <button class="btn btn-xs btn-outline-secondary export-gpx-btn ms-auto"
                        aria-label="Export GPX route">
                    <i class="bi bi-download" aria-hidden="true"></i> Export GPX
                </button>
            </div>`;
    }

    const labelEl = badgeEl.querySelector('.route-label');
    if (labelEl) {
        const tilesSuffix = verified
            ? (claimed.length === 0 ? ' · 0 new tiles reached' : ` ${formatTileBreakdown(claimed)}`)
            : '';
        labelEl.textContent = `${routeDirLabel(route)} · ${skipExpansion ? `${distLabel} (direct)` : distLabel}${tilesSuffix}`;
        // #640: yard / übersquadrat gain, fetched after the card is drawn.
        // A grow mode shows its own achievement as a badge instead (#638,
        // #639): "Yard 412 → 469 (+57)" from the same server delta.
        if (verified && claimed.length > 0) {
            const o = route.objective;
            showAchievementDelta(labelEl, claimed, o ? {
                skip: { zoom: o.zoom, kind: o.kind === 'yard' ? 'yard' : 'uber' },
                onDelta: o.kind !== 'yard' ? null : (delta) => {
                    const d = delta[o.zoom] || delta[String(o.zoom)];
                    const row = infoEl.querySelector('.d-flex');
                    if (!d || !d.yard || !row) return;
                    const badge = objectiveBadge(
                        window.ExploreAchievements.formatYardChange(d.yard.before, d.yard.after, o.zoom),
                        'Your yard before and after riding this road route, over your full ride history.',
                        d.yard.after > d.yard.before,
                    );
                    row.insertBefore(badge, row.querySelector('.export-gpx-btn'));
                },
            } : {});
        }
    }

    infoEl.innerHTML = routeRow();
    infoEl.classList.remove('d-none');

    // Wire up the GPX export.
    const exportBtn = infoEl.querySelector('.export-gpx-btn');
    if (exportBtn) exportBtn.addEventListener('click', () => downloadGpx(routeResult.coordinates, direction));

    plotBtn.innerHTML = '<i class="bi bi-arrow-clockwise" aria-hidden="true"></i> Re-plot';
    plotBtn.disabled = false;
}

// ── GPX export ───────────────────────────────────────────────────

function buildGpx(coordinates) {
    const trkpts = coordinates.map(([lat, lon]) =>
        `    <trkpt lat="${lat}" lon="${lon}"/>`
    ).join('\n');

    return `<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Ride Optimizer"
     xmlns="http://www.topografix.com/GPX/1/1"
     xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
     xsi:schemaLocation="http://www.topografix.com/GPX/1/1 http://www.topografix.com/GPX/1/1/gpx.xsd">
  <metadata><time>${new Date().toISOString()}</time></metadata>
  <trk>
    <name>Exploration Route</name>
    <trkseg>
${trkpts}
    </trkseg>
  </trk>
</gpx>`;
}

function downloadGpx(coordinates, direction) {
    const gpx = buildGpx(coordinates);
    const blob = new Blob([gpx], { type: 'application/gpx+xml' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `exploration-${direction.toLowerCase()}-${Date.now()}.gpx`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    // Revoking right after click() can cancel the download on some iOS
    // Safari versions (#675) — give the browser time to start it first.
    setTimeout(() => URL.revokeObjectURL(url), 10000);
}

// ── Cache management ────────────────────────────────────────────

async function clearCache() {
    if (!confirm('Clear cached coverage tile data? Coverage will be recomputed from your existing activity cache on next load.')) {
        return;
    }
    try {
        await api.invalidateCoverageCache();
        _corridorCoverageCache.clear();
        _corridorRoadlessCache.clear();
        _renderedCoverageKey = null; // force a real re-fetch below
        _renderedTilesSignature = null; // and a real redraw
        if (typeof showToast === 'function') showToast('Coverage cache cleared', 'info');
        loadCoverage();
    } catch (e) {
        if (typeof showToast === 'function') showToast('Failed to clear cache', 'error');
    }
}
