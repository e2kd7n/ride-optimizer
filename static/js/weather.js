/**
 * weather.js — 7-day forecast page (#109, #114)
 */

const TRANSIT_COMFORT_THRESHOLD = 40; // below this → suggest transit

// The forecast endpoints send °F and mph. Thresholds below stay in those
// units; only what's shown is converted to the rider's setting (#672).
/** A °F value as a rounded number in the user's unit, for "58°"-style cells. */
function tempNum(f) {
    return f == null ? '—' : Math.round(window.convertTempF(f));
}

/** A °F value as a full label, e.g. "58°F" / "14°C". */
function tempLabel(f) {
    return f == null ? '—' : window.formatTemperature(window.fahrenheitToCelsius(f), 0);
}

/** An mph value as a full label, e.g. "12 mph" / "19 km/h". */
function windLabel(mph) {
    return mph == null ? '—' : window.formatSpeed(window.mphToKmh(mph), 0);
}

function weatherIcon(precipProb, windMph) {
    if (precipProb >= 70) return 'bi-cloud-rain-heavy text-primary';
    if (precipProb >= 40) return 'bi-cloud-rain text-info';
    if (precipProb >= 20) return 'bi-cloud-drizzle text-secondary';
    if (windMph >= 25)    return 'bi-wind text-secondary';
    if (precipProb >= 5)  return 'bi-cloud-sun text-warning';
    return 'bi-sun text-warning';
}

function dayLabel(dateStr, index) {
    if (index === 0) return 'Today';
    const d = new Date(dateStr + 'T12:00:00');
    return d.toLocaleDateString('en-US', { weekday: 'short' });
}

function favorabilityLabel(fav) {
    const map = { favorable: 'Good', neutral: 'Fair', unfavorable: 'Poor' };
    return map[fav] || fav;
}

function renderForecast(days) {
    const grid = document.getElementById('forecast-grid');
    grid.innerHTML = '';

    days.forEach((day, i) => {
        const isToday = i === 0;
        const icon = weatherIcon(day.precip_prob, day.wind_mph);
        const label = dayLabel(day.date, i);

        const card = document.createElement('div');
        card.className = 'forecast-card' + (isToday ? ' today' : '');
        card.innerHTML = `
            <div class="forecast-day">${label}</div>
            <i class="bi ${icon} forecast-icon"></i>
            <div class="forecast-temps">
                <span class="hi">${tempNum(day.temp_max_f)}°</span>
                <span class="lo"> / ${tempNum(day.temp_min_f)}°</span>
            </div>
            <div class="forecast-detail">
                <i class="bi bi-droplet"></i> ${day.precip_prob}%
                &nbsp;
                <i class="bi bi-wind"></i> ${windLabel(day.wind_mph)}
            </div>
            <span class="comfort-pill ${day.cycling_favorability}">
                ${favorabilityLabel(day.cycling_favorability)}
            </span>
        `;
        grid.appendChild(card);
    });
}

function renderTodayGlance(today) {
    const card = document.getElementById('today-glance');
    const content = document.getElementById('today-glance-content');
    if (!card || !content) return;

    content.innerHTML = `
        <div class="window-metric mb-0">
            <i class="bi bi-speedometer2 text-success"></i>
            <span>${today.comfort_score}/100 comfort</span>
        </div>
        <div class="window-metric mb-0">
            <i class="bi bi-thermometer-half"></i>
            <span>${tempNum(today.temp_max_f)}° / ${tempLabel(today.temp_min_f)}</span>
        </div>
        <div class="window-metric mb-0">
            <i class="bi bi-wind"></i>
            <span>${windLabel(today.wind_mph)} ${today.wind_direction || ''}</span>
        </div>
        <div class="window-metric mb-0">
            <i class="bi bi-droplet"></i>
            <span>${today.precip_prob}% precip</span>
        </div>
    `;
    card.classList.remove('d-none');
}

function maybeShowTransitAlert(today) {
    if (today.comfort_score >= TRANSIT_COMFORT_THRESHOLD) {
        renderTodayGlance(today);
        return;
    }

    const alert = document.getElementById('transit-alert');
    const reason = document.getElementById('transit-reason');

    const parts = [];
    if (today.precip_prob >= 50) parts.push(`${today.precip_prob}% chance of rain`);
    if (today.wind_mph >= 20) parts.push(`${windLabel(today.wind_mph)} winds`);
    if (parts.length === 0) parts.push('conditions are unfavorable for cycling');

    reason.textContent = `Today's forecast shows ${parts.join(' and ')}.`;
    alert.classList.remove('d-none');
}

async function loadForecast() {
    try {
        const data = await window.apiClient.getForecast();
        if (!data || data.status !== 'success' || !data.forecast?.length) {
            throw new Error(data?.message || 'No forecast data');
        }

        renderForecast(data.forecast);
        maybeShowTransitAlert(data.forecast[0]);

        const updated = document.getElementById('forecast-updated');
        if (data.timestamp) {
            const d = new Date(data.timestamp);
            updated.textContent = `Updated ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
        }
    } catch (err) {
        console.error('Failed to load forecast:', err);
        document.getElementById('forecast-grid').innerHTML = '';
        document.getElementById('forecast-error').classList.remove('d-none');
        document.getElementById('forecast-error-msg').textContent =
            err.message || 'Unable to load forecast';
    }
}

/**
 * Format a commute window's per-hour breakdown ("7 AM 58°/6mph/10% · 8 AM
 * 61°/9mph/15%") instead of leaving the reader with only the window's
 * avg/max — the hourly data is already fetched for `optimal_departure` and
 * the "(7–9 AM)" range label, just not shown (#586). Bolds the optimal
 * departure hour and caps at MAX_HOURS so a future longer window can't blow
 * out the card.
 */
function formatWindowHourBreakdown(hours, optimalDeparture) {
    if (!hours || !hours.length) return '';
    const MAX_HOURS = 4;
    const parts = hours.slice(0, MAX_HOURS).map(h => {
        const label = formatHour12(parseInt(h.hour.split(':')[0], 10));
        const gustSuffix = (h.wind_gust_mph - h.wind_mph >= 5) ? ` (g${Math.round(window.convertSpeedMph(h.wind_gust_mph))})` : '';
        const speedUnit = window.getSpeedUnit();
        const text = `${label} ${tempNum(h.temp_f)}°/${Math.round(window.convertSpeedMph(h.wind_mph))}${speedUnit}${gustSuffix}/${h.precip_prob}%`;
        return h.hour === optimalDeparture ? `<strong>${text}</strong>` : text;
    });
    if (hours.length > MAX_HOURS) parts.push(`+${hours.length - MAX_HOURS} more`);
    return parts.join(' · ');
}

function renderWindowMetrics(windowData, contentId) {
    const el = document.getElementById(contentId);
    if (!windowData || windowData.avg_temp_f == null) {
        el.innerHTML = '<div class="text-muted small">No data for this window</div>';
        return;
    }

    const precipColor = windowData.max_precip_prob >= 50 ? 'text-primary' : 'text-muted';
    const windColor   = windowData.avg_wind_mph >= 20   ? 'text-warning' : 'text-muted';

    el.innerHTML = `
        <div class="window-metric">
            <i class="bi bi-thermometer-half"></i>
            <span>${tempLabel(windowData.avg_temp_f)} avg</span>
        </div>
        <div class="window-metric ${precipColor}">
            <i class="bi bi-droplet"></i>
            <span>${windowData.max_precip_prob}% precip</span>
        </div>
        <div class="window-metric ${windColor}">
            <i class="bi bi-wind"></i>
            <span>${windLabel(windowData.avg_wind_mph)} ${windowData.dominant_wind_direction || ''}</span>
        </div>
        ${windowData.optimal_departure ? `
        <div class="window-metric text-success mt-1">
            <i class="bi bi-clock-history"></i>
            <span>Best departure: <strong>${formatHour12(parseInt(windowData.optimal_departure.split(':')[0], 10))}</strong></span>
        </div>
        ` : ''}
        ${windowData.hours && windowData.hours.length ? `
        <div class="window-hour-breakdown text-muted small mt-1">${formatWindowHourBreakdown(windowData.hours, windowData.optimal_departure)}</div>
        ` : ''}
    `;
}

/** Format an hour-of-day (0–23) as a locale-friendly 12-hour label, e.g. "7 AM". */
function formatHour12(hour24) {
    const d = new Date(2000, 0, 1, ((hour24 % 24) + 24) % 24, 0, 0);
    return d.toLocaleTimeString('en-US', { hour: 'numeric', hour12: true });
}

/**
 * Derive a "(7–9 AM)" style range label from a commute window's `hours` array.
 * Each entry's `hour` field is an "HH:MM" string for the start of that hourly
 * bucket, so the window's end is the last bucket's hour + 1 (#373).
 */
function formatWindowRangeLabel(hours) {
    if (!hours || !hours.length) return '';

    const startHour = parseInt(hours[0].hour.split(':')[0], 10);
    const lastHour = parseInt(hours[hours.length - 1].hour.split(':')[0], 10);
    const endHour = lastHour + 1;

    const startLabel = formatHour12(startHour);
    const endLabel = formatHour12(endHour);
    const startMeridiem = startLabel.split(' ')[1];
    const endMeridiem = endLabel.split(' ')[1];

    if (startMeridiem === endMeridiem) {
        return `(${startLabel.split(' ')[0]}–${endLabel})`;
    }
    return `(${startLabel}–${endLabel})`;
}

function updateWindowTimeRange(windowData, labelId) {
    const el = document.getElementById(labelId);
    if (!el) return;
    const label = formatWindowRangeLabel(windowData && windowData.hours);
    el.textContent = label || '';
}

async function loadCommuteWindows() {
    try {
        const res = await fetch('/api/weather/commute-windows');
        const data = await res.json();
        if (!data || data.status !== 'success') throw new Error(data?.message || 'No window data');

        updateWindowTimeRange(data.morning, 'morning-time-range');
        updateWindowTimeRange(data.evening, 'evening-time-range');
        renderWindowMetrics(data.morning, 'morning-content');
        renderWindowMetrics(data.evening, 'evening-content');
    } catch (err) {
        console.error('Failed to load commute windows:', err);
        document.getElementById('morning-content').innerHTML = '';
        document.getElementById('evening-content').innerHTML = '';
        document.getElementById('morning-time-range').textContent = '';
        document.getElementById('evening-time-range').textContent = '';
        document.getElementById('windows-error').classList.remove('d-none');
    }
}

function initComfortLegendPopover() {
    const icon = document.getElementById('comfort-legend-icon');
    if (!icon || typeof bootstrap === 'undefined') return;

    const popover = new bootstrap.Popover(icon, { trigger: 'manual', html: false });

    const hide = () => popover.hide();
    const toggle = (e) => {
        e.preventDefault();
        e.stopPropagation();
        popover.toggle();
    };

    // Manual trigger (rather than the built-in "focus"/"click" triggers) so the
    // same handler reliably opens on both mouse click and touch tap, and closes
    // on outside interaction — Bootstrap's own triggers are inconsistent on iOS Safari.
    icon.addEventListener('click', toggle);
    icon.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') toggle(e);
        if (e.key === 'Escape') hide();
    });
    document.addEventListener('click', (e) => {
        if (e.target !== icon) hide();
    });
}

document.addEventListener('DOMContentLoaded', () => {
    loadForecast();
    loadCommuteWindows();
    initComfortLegendPopover();
});
