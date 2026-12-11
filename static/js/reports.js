/**
 * reports.js — Ride statistics and gear reporting
 */

const api = new APIClient('/api');

let currentPeriod = 'this_year';
// Which sports the page counts (cycling | running | other | all). Defaults to cycling so
// walks and workouts don't show up as "Rides"; the choice is remembered per browser.
const ACTIVITY_CLASSES = ['cycling', 'running', 'other', 'all'];
const CLASS_STORAGE_KEY = 'reports.activityClass';
let currentClass = loadStoredClass();
let currentGearId = null;   // null = all gear
let statsData = null;       // last /api/stats response
let gearData = null;        // last /api/stats/gear response
let gearMeta = {};          // gear_id -> gear object

// #670: each loader only renders the response to its most recent call.
// Tapping "This year" then "All time", or paging the calendar quickly,
// let a slower earlier response land under the newer button or heading.
const _loadSeq = {};
function beginLoad(name) {
    const my = (_loadSeq[name] = (_loadSeq[name] || 0) + 1);
    return () => my === _loadSeq[name];
}

// -----------------------------------------------------------------------
// Boot
// -----------------------------------------------------------------------
document.addEventListener('DOMContentLoaded', () => {
    bindPeriodButtons();
    bindClassButtons();
    bindGearControls();
    bindActivityFilters();
    loadStats();
    loadGear();
    initCalendar();
});

// -----------------------------------------------------------------------
// Period buttons
// -----------------------------------------------------------------------
function bindPeriodButtons() {
    document.querySelectorAll('.period-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            document.querySelectorAll('.period-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            currentPeriod = btn.dataset.period;
            loadStats();
            loadActivities();
        });
    });
}

// -----------------------------------------------------------------------
// Activity class buttons
// -----------------------------------------------------------------------
function loadStoredClass() {
    try {
        const v = localStorage.getItem(CLASS_STORAGE_KEY);
        if (ACTIVITY_CLASSES.includes(v)) return v;
    } catch (e) { /* storage blocked: fall back to the default */ }
    return 'cycling';
}

function bindClassButtons() {
    const buttons = document.querySelectorAll('.class-btn');
    const markActive = () => buttons.forEach(b => {
        const on = b.dataset.class === currentClass;
        b.classList.toggle('active', on);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    markActive();
    buttons.forEach(btn => {
        btn.addEventListener('click', () => {
            if (btn.dataset.class === currentClass) return;
            currentClass = btn.dataset.class;
            try { localStorage.setItem(CLASS_STORAGE_KEY, currentClass); } catch (e) { /* ignore */ }
            markActive();
            // A sport type from the old class (e.g. Walk) would empty the list under the new one.
            document.getElementById('activity-type-filter').value = '';
            loadStats();
            loadActivities();
            loadCalendar();
        });
    });
}

// The stats endpoints send imperial values (`_mi`, `_ft`, `_mph` fields);
// every displayed figure goes through these so it follows the rider's
// metric/imperial setting (#672). Null passes through as null for fmt()'s "—".
const toDist = (mi) => (mi == null ? null : window.convertDistanceMiles(mi));
const toElev = (ft) => (ft == null ? null : window.convertElevationFt(ft));
const toSpeed = (mph) => (mph == null ? null : window.convertSpeedMph(mph));
const distUnit = () => window.getDistanceUnit();
const elevUnit = () => window.getElevationUnit();
const speedUnit = () => window.getSpeedUnit();

/** Local-time YYYY-MM-DD (toISOString() is UTC, so evenings showed tomorrow). */
function localIsoDate(d = new Date()) {
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

// "Rides" only when the page is counting rides.
function unitNoun(n) {
    const ride = currentClass === 'cycling';
    if (n === 1) return ride ? 'ride' : 'activity';
    return ride ? 'rides' : 'activities';
}

// -----------------------------------------------------------------------
// Stats loading
// -----------------------------------------------------------------------
async function loadStats() {
    const isCurrent = beginLoad('stats');
    setLoading(true);
    try {
        const resp = await api.get(`/stats?period=${currentPeriod}&activity_class=${currentClass}`);
        if (!isCurrent()) return;
        if (resp.status === 'no_data') {
            showNoData('No activities cached. Use Settings → Fetch Activities to sync from Strava.');
            return;
        }
        if (resp.status !== 'success') throw new Error(resp.message || 'Unknown error');
        statsData = resp.data;
        renderHeadlineStats(statsData.summary);
        renderRecords(statsData.records);
        renderTypeBreakdown(statsData.by_type);
        populateTypeFilter(statsData.by_type);
        renderMonthlyChart(statsData.by_month);
        renderDistributionChart(statsData.speed_distribution, 'speed-chart', 'speed-chart-label', toSpeed, speedUnit());
        renderDistributionChart(statsData.elevation_distribution, 'elevation-chart', 'elevation-chart-label', toElev, elevUnit());
    } catch (e) {
        if (isCurrent()) showToast(`Failed to load stats: ${e.message}`, 'error');
    } finally {
        if (isCurrent()) setLoading(false);
    }
}

function renderHeadlineStats(s) {
    setText('stat-rides', fmt(s.total_rides));
    setText('stat-rides-label', currentClass === 'cycling' ? 'Rides' : 'Activities');
    // Backend returns distance in miles (`_mi` fields). Label is dynamic per unit
    // preference (#375b) — the value must convert too, or a metric user sees a
    // "Kilometers" label on a number that's still in miles.
    const metric = distUnit() === 'km';
    setText('stat-distance', fmt(toDist(s.total_distance_mi)));
    setText('stat-distance-label', metric ? 'Kilometers' : 'Miles');
    setText('stat-time', fmt(s.total_time_h));
    setText('stat-elevation', fmtInt(toElev(s.total_elevation_ft)));
    setText('stat-elevation-label', metric ? 'Meters Climbed' : 'Feet Climbed');
    setText('stat-avg-distance', s.total_rides ? `avg ${fmt(toDist(s.avg_distance_mi))} ${distUnit()} / ${unitNoun(1)}` : '');
    setText('stat-avg-speed', s.avg_speed_mph ? `avg ${fmt(toSpeed(s.avg_speed_mph))} ${speedUnit()}` : '');
    setText('stat-avg-elevation', s.avg_elevation_ft ? `avg ${fmtInt(toElev(s.avg_elevation_ft))} ${elevUnit()} / ${unitNoun(1)}` : '');
    setText('activity-col-distance', metric ? 'Km' : 'Miles');

    // Secondary stats (Avg HR / Kilojoules / Kudos): hide whichever are null/zero, and
    // reflow the remaining columns evenly rather than leaving a blank gap (#369a).
    const extras = [
        { col: 'stat-hr-col', has: !!s.avg_heartrate, render: () => setText('stat-hr', `${fmt(s.avg_heartrate)} bpm`) },
        { col: 'stat-kj-col', has: !!s.total_kilojoules, render: () => setText('stat-kj', fmtInt(s.total_kilojoules)) },
        { col: 'stat-kudos-col', has: !!s.total_kudos, render: () => setText('stat-kudos', fmt(s.total_kudos)) },
    ];
    const visible = extras.filter(e => e.has);
    const colClass = visible.length === 1 ? 'col-12' : visible.length === 2 ? 'col-6' : 'col-4';
    extras.forEach(e => {
        const col = document.getElementById(e.col);
        if (!col) return;
        if (e.has) {
            e.render();
            col.className = colClass;
            col.style.display = '';
        } else {
            col.style.display = 'none';
        }
    });
    const row = document.getElementById('extra-stats-row');
    if (row) row.style.display = visible.length ? '' : 'none';
}

// Personal Records are computed server-side, filtered to cycling sport types only (#376, #434) —
// so "Fastest Speed" can't surface a non-cycling session, and the record search isn't capped at
// the 1000-activity page-size limit /api/activities used to impose.
function renderRecords(r) {
    const qualifierEl = document.getElementById('records-qualifier');
    // Records are cycling-only under Cycling and All; Running/Other rank that class instead.
    const qualifier = { cycling: '(cycling only)', all: '(cycling only)', running: '(running)', other: '(other sports)' };
    if (qualifierEl) qualifierEl.textContent = (r && Object.keys(r).length) ? qualifier[currentClass] : '';

    if (!r || !Object.keys(r).length) {
        // Clear, or the previous filter's records stay on screen under the new one.
        ['longest', 'elev', 'speed', 'kj'].forEach(k => {
            setText(`rec-${k}`, '—');
            setText(`rec-${k}-name`, '—');
            setText(`rec-${k}-date`, '');
        });
        return;
    }

    if (r.longest_ride) {
        setText('rec-longest', `${fmt(toDist(r.longest_ride.distance_mi))} ${distUnit()}`);
        setRecordName('rec-longest-name', r.longest_ride);
        setText('rec-longest-date', r.longest_ride.date);
    }
    if (r.most_elevation) {
        setText('rec-elev', `${fmtInt(toElev(r.most_elevation.elevation_ft))} ${elevUnit()}`);
        setRecordName('rec-elev-name', r.most_elevation);
        setText('rec-elev-date', r.most_elevation.date);
    }
    if (r.fastest_speed) {
        setText('rec-speed', `${fmt(toSpeed(r.fastest_speed.speed_mph))} ${speedUnit()}`);
        setRecordName('rec-speed-name', r.fastest_speed);
        setText('rec-speed-date', r.fastest_speed.date);
    }
    if (r.most_kilojoules) {
        setText('rec-kj', `${fmtInt(r.most_kilojoules.kilojoules)} kJ`);
        setRecordName('rec-kj-name', r.most_kilojoules);
        setText('rec-kj-date', r.most_kilojoules.date);
        document.getElementById('rec-kj-card').style.display = '';
    } else {
        document.getElementById('rec-kj-card').style.display = 'none';
    }
}

// Sport-type dropdown on the activity list: only the types present for this class + period.
function populateTypeFilter(byType) {
    const sel = document.getElementById('activity-type-filter');
    const prev = sel.value;
    const types = (byType || []).map(t => t.sport_type);
    sel.innerHTML = '<option value="">All Types</option>' +
        types.map(t => `<option value="${escapeHtml(t)}">${escapeHtml(t)}</option>`).join('');
    if (prev && types.includes(prev)) {
        sel.value = prev;
    } else if (prev) {
        sel.value = '';
        loadActivities();
    }
}

function renderTypeBreakdown(byType) {
    const el = document.getElementById('type-breakdown');
    if (!byType || !byType.length) { el.innerHTML = '<div class="text-muted small">No data</div>'; return; }

    const rows = byType.map(t => {
        const icon = sportIcon(t.sport_type);
        return `<div class="d-flex align-items-center justify-content-between py-1 border-bottom-thin">
            <div class="d-flex align-items-center gap-2">
                <span class="fs-14">${icon}</span>
                <span class="fw-medium fs-sm">${escapeHtml(t.sport_type)}</span>
            </div>
            <div class="d-flex gap-3 text-end">
                <span class="metric-pill"><strong>${fmt(t.total_rides)}</strong> ${t.total_rides === 1 ? 'activity' : 'activities'}</span>
                <span class="metric-pill"><strong>${fmt(toDist(t.total_distance_mi))}</strong> ${distUnit()}</span>
                <span class="metric-pill"><strong>${fmtInt(toElev(t.total_elevation_ft))}</strong> ${elevUnit()}</span>
            </div>
        </div>`;
    }).join('');
    el.innerHTML = rows;
}

function renderMonthlyChart(byMonth) {
    const el = document.getElementById('monthly-chart');
    const labelEl = document.getElementById('monthly-chart-label');
    if (!byMonth || !byMonth.length) { el.innerHTML = '<div class="text-muted small">No data</div>'; return; }

    const maxDist = Math.max(...byMonth.map(m => m.total_distance_mi), 1);
    el.innerHTML = byMonth.map(m => {
        const h = Math.max(Math.round((m.total_distance_mi / maxDist) * 100), 2);
        const label = m.month;
        return `<div class="bar" data-height="${h}" title="${label}: ${fmt(toDist(m.total_distance_mi))} ${distUnit()}, ${fmt(m.total_rides)} rides" aria-label="${label}"></div>`;
    }).join('');
    el.querySelectorAll('.bar[data-height]').forEach(bar => { bar.style.height = `${bar.dataset.height}%`; });

    // Show first and last month label
    const first = byMonth[0].month;
    const last = byMonth[byMonth.length - 1].month;
    labelEl.textContent = first === last ? first : `${first} – ${last}`;
}

// `convert` maps the backend's imperial bin edges (b.min/b.max) into the
// rider's unit; bins without numeric edges fall back to the server's label.
function renderDistributionChart(data, chartId, labelId, convert, unit) {
    const el = document.getElementById(chartId);
    const labelEl = document.getElementById(labelId);
    if (!data || !data.length) { el.innerHTML = '<div class="text-muted small">No data</div>'; return; }

    const binLabel = (b) => (typeof b.min === 'number' && typeof b.max === 'number')
        ? `${Math.round(convert(b.min))}-${Math.round(convert(b.max))}`
        : b.label;
    const maxCount = Math.max(...data.map(b => b.count), 1);
    el.innerHTML = data.map(b => {
        const h = Math.max(Math.round((b.count / maxCount) * 100), 2);
        const label = binLabel(b);
        return `<div class="bar" data-height="${h}" title="${label} ${unit}: ${b.count} rides" aria-label="${label} ${unit}"></div>`;
    }).join('');
    el.querySelectorAll('.bar[data-height]').forEach(bar => { bar.style.height = `${bar.dataset.height}%`; });

    const first = binLabel(data[0]);
    const last = binLabel(data[data.length - 1]);
    labelEl.textContent = `${first} – ${last} ${unit}`;
}

// -----------------------------------------------------------------------
// Gear
// -----------------------------------------------------------------------
async function loadGear() {
    try {
        const resp = await api.get('/stats/gear');
        if (resp.status !== 'success') return;
        gearData = resp.data;

        // Build lookup
        gearMeta = {};
        for (const g of gearData.gear) gearMeta[g.id] = g;

        renderGearCards(gearData);
        // Load activities after gear so we can show gear names
        loadActivities();
    } catch (e) {
        showToast(`Failed to load gear: ${e.message}`, 'warning');
        loadActivities(); // still load activities without gear
    }
}

function gearDisplayName(g) {
    if (g.name && g.name !== g.id) return g.name;
    const typeLabel = g.type === 'bike' ? 'Bike' : g.type === 'shoe' ? 'Shoes' : 'Gear';
    return `${typeLabel} (${g.id.slice(-4)})`;
}

function renderGearCards(data) {
    const container = document.getElementById('gear-cards');
    const statusEl = document.getElementById('gear-cache-status');
    const unnamed = data.gear.some(g => !g.name || g.name === g.id);
    statusEl.textContent = (!data.gear_cache_available || unnamed)
        ? 'Some gear has no name — name it in Settings → Strava → Name your gear'
        : '';

    if (!data.gear.length && !data.unassigned.total_rides) {
        container.innerHTML = '<div class="text-muted small">No gear data. Re-fetch activities from Strava after syncing gear.</div>';
        return;
    }

    const cards = data.gear.map(g => {
        const typeIcon = g.type === 'bike' ? '🚲' : g.type === 'shoe' ? '👟' : '⚙️';
        const primary = g.primary ? '<span class="badge bg-primary ms-1 fs-9">Primary</span>' : '';
        const lastUsed = g.last_used ? `Last used ${g.last_used}` : '';
        const displayName = gearDisplayName(g);
        return `<div class="col-12 col-md-6">
            <div class="card gear-card p-2" data-gear-id="${escapeHtml(g.id)}" role="button"
                 tabindex="0" aria-label="Filter by ${escapeHtml(displayName)}">
                <div class="d-flex justify-content-between align-items-start">
                    <div>
                        <span class="fs-14">${typeIcon}</span>
                        <span class="gear-name ms-1">${escapeHtml(displayName)}</span>${primary}
                    </div>
                </div>
                <div class="gear-meta">${escapeHtml(g.brand_name || '')} ${escapeHtml(g.model_name || '')} ${escapeHtml(lastUsed)}</div>
                <div class="gear-stats">
                    <div class="gear-stat"><span class="gear-stat-value">${fmt(g.total_rides)}</span><span class="gear-stat-label">rides</span></div>
                    <div class="gear-stat"><span class="gear-stat-value">${fmt(toDist(g.total_distance_mi))}</span><span class="gear-stat-label">${distUnit()}</span></div>
                    <div class="gear-stat"><span class="gear-stat-value">${fmtInt(toElev(g.total_elevation_ft))}</span><span class="gear-stat-label">${elevUnit()}</span></div>
                    <div class="gear-stat"><span class="gear-stat-value">${fmt(g.total_time_h)}</span><span class="gear-stat-label">hrs</span></div>
                </div>
            </div>
        </div>`;
    }).join('');

    // Unassigned row if any
    const u = data.unassigned;
    const unassignedCard = u.total_rides ? `<div class="col-12 col-md-6">
        <div class="card gear-card p-2" data-gear-id="__unassigned__" role="button" tabindex="0" aria-label="Filter unassigned rides">
            <div class="gear-name text-muted">⚙️ No Gear Assigned</div>
            <div class="gear-stats">
                <div class="gear-stat"><span class="gear-stat-value">${fmt(u.total_rides)}</span><span class="gear-stat-label">rides</span></div>
                <div class="gear-stat"><span class="gear-stat-value">${fmt(toDist(u.total_distance_mi))}</span><span class="gear-stat-label">${distUnit()}</span></div>
            </div>
        </div>
    </div>` : '';

    container.innerHTML = cards + unassignedCard;

    // Bind click handlers
    container.querySelectorAll('.gear-card').forEach(card => {
        card.addEventListener('click', () => selectGear(card.dataset.gearId));
        card.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') selectGear(card.dataset.gearId); });
    });
}

function selectGear(gearId) {
    const cards = document.querySelectorAll('.gear-card');
    const clearBtn = document.getElementById('clear-gear-filter-btn');

    if (currentGearId === gearId) {
        // Deselect
        currentGearId = null;
        cards.forEach(c => c.classList.remove('active'));
        clearBtn.style.display = 'none';
    } else {
        currentGearId = gearId;
        cards.forEach(c => c.classList.toggle('active', c.dataset.gearId === gearId));
        clearBtn.style.display = '';
    }
    loadActivities();
}

function bindGearControls() {
    // Sync Gear / Repair Gear Names now live in Settings → Strava (#369b) — only the
    // Clear Filter control remains here, and only shown while a gear filter is active.
    document.getElementById('clear-gear-filter-btn').addEventListener('click', () => {
        currentGearId = null;
        document.querySelectorAll('.gear-card').forEach(c => c.classList.remove('active'));
        document.getElementById('clear-gear-filter-btn').style.display = 'none';
        loadActivities();
    });
}

// -----------------------------------------------------------------------
// Activity list
// -----------------------------------------------------------------------
function bindActivityFilters() {
    document.getElementById('activity-type-filter').addEventListener('change', loadActivities);
    document.getElementById('activity-sort').addEventListener('change', loadActivities);
}

async function loadActivities() {
    const sportType = document.getElementById('activity-type-filter').value;
    const sort = document.getElementById('activity-sort').value;

    let url = `/activities?period=${currentPeriod}&activity_class=${currentClass}&sort=${sort}&limit=200`;
    if (currentGearId && currentGearId !== '__unassigned__') url += `&gear_id=${encodeURIComponent(currentGearId)}`;
    if (sportType) url += `&sport_type=${encodeURIComponent(sportType)}`;

    const tbody = document.getElementById('activity-table-body');
    const footer = document.getElementById('activity-table-footer');
    const title = document.getElementById('activity-list-title');
    tbody.innerHTML = '<tr><td colspan="6" class="text-muted small ps-2">Loading…</td></tr>';
    const isCurrent = beginLoad('activities');

    try {
        const resp = await api.get(url);
        if (!isCurrent()) return;
        if (resp.status !== 'success') throw new Error(resp.message || 'Error');

        const { activities, total } = resp.data;

        // Filter unassigned client-side (API doesn't support gear_id=null filter)
        const list = currentGearId === '__unassigned__'
            ? activities.filter(a => !a.gear_id)
            : activities;

        // Gear name for title
        let gearLabel = '';
        if (currentGearId && currentGearId !== '__unassigned__') {
            const g = gearMeta[currentGearId];
            gearLabel = g ? `— ${gearDisplayName(g)}` : `— ${currentGearId}`;
        } else if (currentGearId === '__unassigned__') {
            gearLabel = '— No Gear Assigned';
        }
        title.textContent = gearLabel;

        if (!list.length) {
            tbody.innerHTML = '<tr><td colspan="6" class="text-muted small ps-2">No activities</td></tr>';
            footer.textContent = '';
            return;
        }

        tbody.innerHTML = list.map(a => {
            const gearObj = a.gear_id && gearMeta[a.gear_id] ? gearMeta[a.gear_id] : null;
            const rawName = a.gear_name || (gearObj ? gearObj.name : '');
            const gearName = (rawName && rawName !== a.gear_id) ? rawName : (gearObj ? gearDisplayName(gearObj) : '');
            const gearType = a.gear_type || (gearObj ? gearObj.type : '');
            const gearIcon = gearType === 'bike' ? '🚲' : gearType === 'shoe' ? '👟' : gearType ? '⚙️' : '';
            const gearLabel = gearName ? `${gearIcon} ${escapeHtml(gearName)}` : '';
            const hrCell = a.average_heartrate ? `${Math.round(a.average_heartrate)}` : '—';
            const typeBadge = typeBadgeHtml(a.sport_type);
            return `<tr class="activity-row">
                <td class="ps-2">
                    <div class="activity-name" title="${escapeHtml(a.name)}">${escapeHtml(a.name)}</div>
                    <div class="fs-10 text-color-muted">${a.date} ${typeBadge} ${gearLabel ? '· ' + gearLabel : ''}</div>
                </td>
                <td class="text-end">${fmt(toDist(a.distance_mi))}</td>
                <td class="text-end">${fmtTime(a.time_h)}</td>
                <td class="text-end" title="${elevUnit()}">${fmtInt(toElev(a.elevation_ft))}</td>
                <td class="text-end" title="${speedUnit()}">${fmt(toSpeed(a.speed_mph))}</td>
                <td class="text-end pe-2">${hrCell}</td>
            </tr>`;
        }).join('');

        const shown = list.length;
        footer.textContent = shown < total
            ? `Showing ${shown} of ${total} activities`
            : `${total} ${total === 1 ? 'activity' : 'activities'}`;
    } catch (e) {
        if (!isCurrent()) return;
        tbody.innerHTML = `<tr><td colspan="6" class="text-danger small ps-2">Error: ${escapeHtml(e.message)}</td></tr>`;
        footer.textContent = '';
    }
}

// -----------------------------------------------------------------------
// Calendar (#485) — per-day activity counts + Strava backfill for a
// specific month, so gaps left by the 500-most-recent fetch cap (#486)
// can be filled in by date range instead of only "fetch newest."
// -----------------------------------------------------------------------
const MONTH_NAMES = ['January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December'];
const DOW_NAMES = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'];

let calYear = new Date().getFullYear();
let calMonth = new Date().getMonth() + 1; // 1-12

function initCalendar() {
    const monthSel = document.getElementById('cal-month');
    monthSel.innerHTML = MONTH_NAMES.map((m, i) => `<option value="${i + 1}">${m}</option>`).join('');

    const yearSel = document.getElementById('cal-year');
    const nowYear = new Date().getFullYear();
    const years = [];
    for (let y = nowYear + 1; y >= 2000; y--) years.push(y);
    yearSel.innerHTML = years.map(y => `<option value="${y}">${y}</option>`).join('');

    monthSel.value = String(calMonth);
    yearSel.value = String(calYear);

    monthSel.addEventListener('change', () => { calMonth = parseInt(monthSel.value, 10); loadCalendar(); });
    yearSel.addEventListener('change', () => { calYear = parseInt(yearSel.value, 10); loadCalendar(); });

    document.getElementById('cal-prev').addEventListener('click', () => shiftCalendar(-1));
    document.getElementById('cal-next').addEventListener('click', () => shiftCalendar(1));
    document.getElementById('cal-backfill-btn').addEventListener('click', backfillCurrentMonth);

    loadCalendar();
}

function shiftCalendar(delta) {
    calMonth += delta;
    if (calMonth > 12) { calMonth = 1; calYear++; }
    if (calMonth < 1) { calMonth = 12; calYear--; }
    document.getElementById('cal-month').value = String(calMonth);
    document.getElementById('cal-year').value = String(calYear);
    loadCalendar();
}

async function loadCalendar() {
    const grid = document.getElementById('cal-grid');
    const summaryEl = document.getElementById('cal-summary');
    grid.innerHTML = '<div class="text-muted small">Loading…</div>';
    summaryEl.textContent = '';
    const isCurrent = beginLoad('calendar');

    try {
        const resp = await api.get(`/stats/calendar?year=${calYear}&month=${calMonth}&activity_class=${currentClass}`);
        if (!isCurrent()) return;
        if (resp.status !== 'success') throw new Error(resp.message || 'Error');
        renderCalendar(resp.data);
    } catch (e) {
        if (!isCurrent()) return;
        grid.innerHTML = `<div class="text-danger small">Error: ${escapeHtml(e.message)}</div>`;
    }
}

function renderCalendar(data) {
    const grid = document.getElementById('cal-grid');
    const summaryEl = document.getElementById('cal-summary');
    const { days, month_summary: s } = data;

    const firstDow = new Date(data.year, data.month - 1, 1).getDay(); // 0=Sun
    const todayIso = localIsoDate();
    const maxCount = Math.max(...days.map(d => d.count), 1);

    let html = DOW_NAMES.map(d => `<div class="cal-dow">${d}</div>`).join('');
    for (let i = 0; i < firstDow; i++) html += '<div class="cal-day cal-day-empty"></div>';

    html += days.map(d => {
        const dayNum = parseInt(d.date.slice(-2), 10);
        const isToday = d.date === todayIso;
        const cls = ['cal-day'];
        if (isToday) cls.push('cal-today');
        let opacityAttr = '';
        let title = `${d.date}: no activities`;
        if (d.count > 0) {
            cls.push('cal-has-activity');
            const opacity = 0.35 + 0.65 * (d.count / maxCount);
            opacityAttr = `data-opacity="${opacity.toFixed(2)}"`;
            title = `${d.date}: ${d.count} ${unitNoun(d.count)}, ${fmt(toDist(d.distance_mi))} ${distUnit()}`;
        }
        return `<div class="${cls.join(' ')}" ${opacityAttr} title="${escapeHtml(title)}">
            <span>${dayNum}</span>${d.count > 0 ? `<span class="cal-day-count">${d.count}</span>` : ''}
        </div>`;
    }).join('');

    grid.innerHTML = html;
    grid.querySelectorAll('.cal-day[data-opacity]').forEach(day => { day.style.opacity = day.dataset.opacity; });

    if (s.total_rides > 0) {
        summaryEl.textContent = `${s.total_rides} ${unitNoun(s.total_rides)} · ${fmt(toDist(s.total_distance_mi))} ${distUnit()} · ${fmtInt(toElev(s.total_elevation_ft))} ${elevUnit()} this month`;
    } else {
        summaryEl.textContent = 'No activities cached for this month — use "Backfill this month" if you expect rides here.';
    }
}

async function backfillCurrentMonth() {
    const btn = document.getElementById('cal-backfill-btn');
    const statusEl = document.getElementById('cal-backfill-status');
    const daysInMonth = new Date(calYear, calMonth, 0).getDate();
    const afterDate = `${calYear}-${String(calMonth).padStart(2, '0')}-01`;
    const beforeDate = `${calYear}-${String(calMonth).padStart(2, '0')}-${String(daysInMonth).padStart(2, '0')}`;

    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1" role="status" aria-hidden="true"></span> Requesting…';
    statusEl.classList.remove('d-none');
    statusEl.textContent = 'Checking connected sources…';

    try {
        // #619: /sync pulls from whichever sources are connected (Strava,
        // Garmin, …), not just Strava.
        const res = await api.post('/sync', { after_date: afterDate, before_date: beforeDate, limit: 1000 });
        const names = (res.sources || []).map(s => ({ strava: 'Strava', garmin: 'Garmin' }[s] || s));
        if (names.length) statusEl.textContent = `Fetching from ${names.join(' and ')}…`;
        pollCalendarBackfillStatus();
    } catch (e) {
        btn.disabled = false;
        btn.innerHTML = '<i class="bi bi-cloud-download"></i> Backfill this month';
        const msg = e && e.status === 409
            ? 'Another fetch is already running — try again shortly.'
            : ((e && e.message) || 'Failed to start backfill');
        statusEl.textContent = msg;
        if (typeof showToast === 'function') showToast(msg, e && e.status === 400 ? 'warning' : 'error');
    }
}

function pollCalendarBackfillStatus() {
    const btn = document.getElementById('cal-backfill-btn');
    const statusEl = document.getElementById('cal-backfill-status');

    function resetBtn() {
        btn.disabled = false;
        btn.innerHTML = '<i class="bi bi-cloud-download"></i> Backfill this month';
    }

    window.pollJob({
        intervalMs: 3000,
        fetchStatus: () => api.get('/sync/status'),
        onGiveUp: (reason) => {
            resetBtn();
            if (typeof showToast === 'function') {
                showToast(reason === 'timeout' ? 'Backfill is taking unusually long' : 'Lost connection while checking backfill status', 'warning');
            }
        },
        onStatus: (job) => {
            statusEl.textContent = job.label || 'Fetching…';

            if (job.status === 'done' || job.status === 'error') {
                resetBtn();
                if (typeof showToast === 'function') {
                    showToast(job.label || (job.status === 'done' ? 'Backfill complete' : 'Backfill failed'),
                        job.status === 'done' ? 'success' : 'error');
                }
                if (job.status === 'done') {
                    loadCalendar();
                    loadStats();
                    loadActivities();
                }
                return job.status;
            }
            return 'running';
        },
    });
}

// -----------------------------------------------------------------------
// Helpers
// -----------------------------------------------------------------------
function setLoading(on) {
    document.getElementById('loading-indicator').classList.toggle('d-none', !on);
}

function showNoData(msg) {
    document.getElementById('stat-rides').textContent = '—';
    document.getElementById('stat-distance').textContent = '—';
    document.getElementById('stat-time').textContent = '—';
    document.getElementById('stat-elevation').textContent = '—';
    showToast(msg, 'warning', { duration: 0 });
}

function setText(id, val) {
    const el = document.getElementById(id);
    if (el) el.textContent = val ?? '—';
}

// Record names link out to the activity on Strava/Garmin Connect (whichever it was imported
// from) — there's no in-app activity detail page to link to.
function setRecordName(id, rec) {
    const el = document.getElementById(id);
    if (!el) return;
    if (!rec.url) { el.textContent = rec.name ?? '—'; return; }
    const service = rec.source === 'garmin' ? 'Garmin Connect' : 'Strava';
    const a = document.createElement('a');
    a.href = rec.url;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    a.textContent = rec.name ?? '—';
    a.title = `${rec.name ?? 'Activity'} — view on ${service}`;
    const icon = document.createElement('i');
    icon.className = 'bi bi-box-arrow-up-right ms-1';
    icon.setAttribute('aria-hidden', 'true');
    a.appendChild(icon);
    el.replaceChildren(a);
}

function fmt(n) {
    if (n == null) return '—';
    return Number(n).toLocaleString(undefined, { maximumFractionDigits: 1 });
}

function fmtInt(n) {
    if (n == null) return '—';
    return Math.round(n).toLocaleString();
}

function fmtTime(hours) {
    if (hours == null) return '—';
    const h = Math.floor(hours);
    const m = Math.round((hours - h) * 60);
    return m > 0 ? `${h}h ${m}m` : `${h}h`;
}

function sportIcon(type) {
    const icons = {
        'Ride': '🚴', 'GravelRide': '🪨', 'EBikeRide': '⚡', 'VirtualRide': '💻',
        'Run': '🏃', 'Walk': '🚶', 'Hike': '🥾', 'Swim': '🏊',
        'WeightTraining': '🏋️', 'Yoga': '🧘',
    };
    return icons[type] || '🏅';
}

function typeBadgeHtml(type) {
    const colors = {
        'Ride': 'primary', 'GravelRide': 'warning', 'EBikeRide': 'success',
        'VirtualRide': 'secondary', 'Run': 'info',
    };
    const cls = colors[type] || 'light';
    return `<span class="badge bg-${cls} type-badge">${escapeHtml(type || '')}</span>`;
}
