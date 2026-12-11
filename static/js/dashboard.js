/**
 * Dashboard page logic
 * Loads and displays weather, recommendations, and route status
 * (initialization happens in the DOMContentLoaded listener at the bottom
 * of this file)
 */

/**
 * Load all dashboard data
 */
async function loadDashboard() {
    // Fetch workout data first so weather pill and workout strip can render
    await fetchTodayWorkout();

    await Promise.all([
        loadWeather(),
        loadWorkoutStrip(),
        loadRecommendation(),
        loadRouteStatus(),
        loadHourlyForecast(),
        loadLongRideRecommendation()
    ]);
}

/**
 * Workout type badge class for TrainerRoad integration (#519, SEM-3).
 * A single neutral, --workout-color-based class for every type — workout
 * *category* isn't a value judgment, so it must never share bg-success/
 * warning/danger with the fit-quality badges rendered alongside it.
 */
const WORKOUT_TYPE_BADGE_CLASS = 'badge-workout-type';

/**
 * Shared score-to-rating bucketing for every verdict on the "Today" screen
 * (hero panel, route status, workout fit, ride options), so they all agree on
 * what a given score means (#546, SEM-2). Three buckets, not five — that's
 * all the semantic tokens (--success/--warning/--danger) the app has.
 */
function scoreToRating(score) {
    return score >= 70 ? 'good' : score >= 50 ? 'warn' : 'bad';
}

/**
 * Word + icon for each rating (Brand Book §Glance layer). Every verdict is
 * carried by colour, word and icon together, so it still reads for a
 * colour-blind rider or on a washed-out screen. The `verdict-<rating>` class
 * supplies the matching fill and text colour.
 */
const VERDICTS = {
    good: { word: 'Good', icon: 'bi-check-circle-fill' },
    warn: { word: 'Fair', icon: 'bi-exclamation-triangle-fill' },
    bad:  { word: 'Poor', icon: 'bi-x-circle-fill' },
};

/** Compact pill form of a verdict; `text` defaults to the verdict word. */
function verdictChip(rating, text) {
    const v = VERDICTS[rating] || VERDICTS.warn;
    return `<span class="verdict-chip verdict-${rating}">`
        + `<i class="bi ${v.icon}" aria-hidden="true"></i>${text || v.word}</span>`;
}

/**
 * Shared workout data cache — fetched once per dashboard load,
 * used by both the workout strip and the weather banner pill.
 */
let _todayWorkout = null;
let _trainerRoadStatus = null;

async function fetchTodayWorkout() {
    try {
        _trainerRoadStatus = await window.apiClient.getTrainerRoadStatus();
        if (!_trainerRoadStatus.connected) {
            _todayWorkout = null;
            return;
        }
        const data = await window.apiClient.getTrainerRoadToday();
        _todayWorkout = data.has_workout ? data.workout : null;
    } catch (e) {
        _todayWorkout = null;
        _trainerRoadStatus = null;
    }
}

function isWorkoutDataStale() {
    if (!_trainerRoadStatus || !_trainerRoadStatus.last_sync) return false;
    const hoursSinceSync = (Date.now() - new Date(_trainerRoadStatus.last_sync)) / 3600000;
    return hoursSinceSync > 24;
}

/**
 * Workout options cache — fetched from /api/workout-options
 */
let _workoutOptions = null;

/**
 * Load workout strip between weather banner and hero card.
 * When a workout is scheduled, fetches unified options and renders
 * an option selector (commute, dedicated ride, indoor).
 */
async function loadWorkoutStrip() {
    const container = document.getElementById('workout-strip');
    if (!container) return;

    if (!_todayWorkout) {
        container.style.display = 'none';
        return;
    }

    try {
        const data = await window.apiClient.fetch('/workout-options');

        if (data.status !== 'success') {
            renderBasicWorkoutStrip(container);
            return;
        }

        _workoutOptions = data;
        const esc = window.escapeHtml;
        const w = data.workout;
        const typeBadgeClass = WORKOUT_TYPE_BADGE_CLASS;
        const stale = isWorkoutDataStale();
        const staleBadge = stale
            ? '<span class="badge bg-warning text-dark ms-2"><i class="bi bi-exclamation-triangle" aria-hidden="true"></i> Stale</span>'
            : '';

        let html = `
            <div class="workout-strip">
                <i class="bi bi-lightning-charge workout-strip-icon" aria-hidden="true"></i>
                <div>
                    <div class="workout-strip-name">${esc(w.name)}${staleBadge}</div>
                    <div class="workout-strip-meta">
                        <span class="badge ${typeBadgeClass}">${esc(w.type || 'Workout')}</span>
                        ${w.duration_minutes ? `<span><i class="bi bi-clock" aria-hidden="true"></i> ${w.duration_minutes} min</span>` : ''}
                        ${w.tss ? `<span><i class="bi bi-speedometer2" aria-hidden="true"></i> TSS ${w.tss}</span>` : ''}
                    </div>
                </div>
            </div>`;

        if (!data.weather_suitable) {
            html += `
                <div class="alert alert-warning py-2 px-3 mt-2 mb-0 d-flex align-items-start gap-2 small" role="alert">
                    <i class="bi bi-house-door mt-1 flex-shrink-0" aria-hidden="true"></i>
                    <div>
                        <strong>Indoor trainer recommended.</strong>
                        ${data.indoor_reason ? esc(data.indoor_reason) + '.' : ''}
                    </div>
                </div>`;
        } else {
            html += renderWorkoutOptionCards(data.options, esc);
        }

        container.innerHTML = html;
        container.style.display = '';

        bindWorkoutOptionCards(container);
    } catch (error) {
        console.warn('Workout options unavailable:', error);
        renderBasicWorkoutStrip(container);
    }
}

/**
 * Select one workout option card. The cards are role="button", so they get
 * Enter/Space activation alongside click (#675) and report their selection
 * through aria-pressed, not just the `active` class.
 */
function selectWorkoutOptionCard(container, card) {
    container.querySelectorAll('.workout-option-card').forEach(c => {
        c.classList.toggle('active', c === card);
        c.setAttribute('aria-pressed', c === card ? 'true' : 'false');
    });
}

function bindWorkoutOptionCards(container) {
    container.querySelectorAll('.workout-option-card').forEach(card => {
        card.setAttribute('aria-pressed', card.classList.contains('active') ? 'true' : 'false');
        card.addEventListener('click', () => selectWorkoutOptionCard(container, card));
        card.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
                e.preventDefault();
                selectWorkoutOptionCard(container, card);
            }
        });
    });
}

function renderBasicWorkoutStrip(container) {
    if (!_todayWorkout) { container.style.display = 'none'; return; }
    const esc = window.escapeHtml;
    const w = _todayWorkout;
    const typeBadgeClass = WORKOUT_TYPE_BADGE_CLASS;
    container.innerHTML = `
        <div class="workout-strip">
            <i class="bi bi-lightning-charge workout-strip-icon" aria-hidden="true"></i>
            <div>
                <div class="workout-strip-name">${esc(w.name)}</div>
                <div class="workout-strip-meta">
                    <span class="badge ${typeBadgeClass}">${esc(w.type || 'Workout')}</span>
                    ${w.duration_minutes ? `<span><i class="bi bi-clock" aria-hidden="true"></i> ${w.duration_minutes} min</span>` : ''}
                    ${w.tss ? `<span><i class="bi bi-speedometer2" aria-hidden="true"></i> TSS ${w.tss}</span>` : ''}
                </div>
            </div>
        </div>`;
    container.style.display = '';
}

function renderWorkoutOptionCards(options, esc) {
    const cards = [];

    if (options.commute) {
        const c = options.commute;
        // fit_score 0 is the API's "no workout-fit data" sentinel
        // (commute_bp), so 0 stays the neutral badge, not a "Poor 0" chip.
        const scorePct = Math.round((c.fit_score || 0) * 100);
        cards.push(`
            <div class="workout-option-card active" data-option="commute" role="button" tabindex="0">
                <div class="workout-option-label"><i class="bi bi-signpost-2"></i> Commute${c.is_extended ? '+Workout' : ''}</div>
                <div class="fw-semibold small">${esc((c.route && c.route.name) || 'Commute route')}</div>
                <div class="d-flex gap-2 small text-muted">
                    ${c.duration_minutes ? `<span>${c.duration_minutes} min</span>` : ''}
                    ${c.route && c.route.distance ? `<span>${window.formatDistance(c.route.distance)}</span>` : ''}
                </div>
                ${scorePct > 0
                    ? `<span class="mt-1">${verdictChip(scoreToRating(scorePct), `${scorePct} fit`)}</span>`
                    : '<span class="badge bg-secondary mt-1">Commute fit</span>'}
            </div>`);
    }

    if (options.workout_ride) {
        const wr = options.workout_ride;
        // fit_score 0 is the API's "no workout-fit data" sentinel
        // (commute_bp), so 0 stays the neutral badge, not a "Poor 0" chip.
        const scorePct = Math.round((wr.fit_score || 0) * 100);
        cards.push(`
            <div class="workout-option-card" data-option="workout_ride" role="button" tabindex="0">
                <div class="workout-option-label"><i class="bi bi-bicycle"></i> Dedicated Ride</div>
                <div class="fw-semibold small">${esc((wr.route && wr.route.name) || 'Best match')}</div>
                <div class="d-flex gap-2 small text-muted">
                    ${wr.duration_minutes ? `<span>${wr.duration_minutes} min</span>` : ''}
                    ${wr.route && wr.route.distance ? `<span>${window.formatDistance(wr.route.distance)}</span>` : ''}
                </div>
                ${scorePct > 0
                    ? `<span class="mt-1">${verdictChip(scoreToRating(scorePct), `${scorePct} match`)}</span>`
                    : '<span class="badge bg-secondary mt-1">Best match</span>'}
            </div>`);
    }

    if (options.group_ride) {
        const gr = options.group_ride;
        cards.push(`
            <div class="workout-option-card${!options.commute ? ' active' : ''}" data-option="group_ride" role="button" tabindex="0">
                <div class="workout-option-label"><i class="bi bi-people"></i> Group Ride</div>
                <div class="fw-semibold small">${esc(gr.name)}</div>
                <div class="d-flex gap-2 small text-muted">
                    ${gr.avg_duration_minutes ? `<span>~${gr.avg_duration_minutes} min</span>` : ''}
                    ${gr.avg_distance_miles ? `<span>~${window.formatDistance(window.milesToKm(gr.avg_distance_miles))}</span>` : ''}
                </div>
                <span class="badge bg-secondary mt-1">${gr.frequency}x ridden</span>
            </div>`);
    }

    if (options.indoor) {
        cards.push(`
            <div class="workout-option-card" data-option="indoor" role="button" tabindex="0">
                <div class="workout-option-label"><i class="bi bi-house-door"></i> Indoor</div>
                <div class="fw-semibold small">Trainer</div>
                <div class="d-flex gap-2 small text-muted">
                    ${options.indoor.duration_minutes ? `<span>${options.indoor.duration_minutes} min</span>` : ''}
                </div>
                <span class="badge bg-secondary mt-1">Full control</span>
            </div>`);
    }

    if (cards.length === 0) return '';
    return `<div class="workout-options-row mt-2">${cards.join('')}</div>`;
}

/**
 * Build workout fit row HTML for the hero card (Design B §2B).
 * Inline annotation with burnt-orange left border, not a standalone alert.
 */
function renderWorkoutFitRow(rec) {
    const workoutFit = rec.workout_fit;
    if (!workoutFit) return '';

    const esc = window.escapeHtml;
    const fitScore = workoutFit.fit_score || 0;
    const isIndoor = workoutFit.indoor_fallback;

    const WORKOUT_TYPE_ICONS = {
        'Endurance': 'bi-heart-pulse',
        'Tempo':     'bi-speedometer',
        'Threshold': 'bi-lightning',
        'VO2Max':    'bi-fire',
        'Sprint':    'bi-lightning-charge',
        'Anaerobic': 'bi-lightning-charge-fill',
        'Recovery':  'bi-heart',
    };

    const fitChip = verdictChip(scoreToRating(fitScore * 100));
    const typeIcon = WORKOUT_TYPE_ICONS[workoutFit.workout_type] || 'bi-activity';

    const wType = esc(workoutFit.workout_type || '');
    const reasons = (workoutFit.fit_reasons || []).map(r => esc(r)).join(' · ');

    let html = `
        <div class="workout-fit-row" role="status">
            <div class="workout-fit-row-header">
                <i class="bi ${typeIcon}" aria-hidden="true"></i>
                <span class="fw-semibold">Workout fit:</span>
                <span class="ms-auto">${fitChip}</span>
            </div>
            ${reasons ? `<div class="workout-fit-row-reasons">${reasons}</div>` : ''}`;

    if (isIndoor) {
        const indoorReason = workoutFit.indoor_reason
            ? esc(workoutFit.indoor_reason) + '.'
            : `${wType} efforts need controlled conditions for consistent target power.`;
        html += `
            <div class="alert alert-warning py-2 px-3 mb-2 d-flex align-items-start gap-2 small" role="alert">
                <i class="bi bi-house-door mt-1 flex-shrink-0" aria-hidden="true"></i>
                <div>
                    <strong>Indoor trainer recommended.</strong>
                    ${indoorReason}
                </div>
            </div>`;
    }

    html += '</div>';
    return html;
}

/**
 * Build compact workout fit line for secondary/compare cards (Design B §3).
 */
function renderWorkoutFitCompact(rec) {
    const workoutFit = rec.workout_fit;
    if (!workoutFit) return '';

    const esc = window.escapeHtml;
    const fitScore = workoutFit.fit_score || 0;
    const fitChip = verdictChip(scoreToRating(fitScore * 100));
    const wName = esc(workoutFit.workout_name || 'Workout');
    // #587 — reuse the same workout-fit-row-reasons caption the hero card
    // (renderWorkoutFitRow, above) and #519's ride-option cards already use,
    // instead of leaving this card's rating unexplained.
    const reasons = (workoutFit.fit_reasons || []).map(r => esc(r)).join(' · ');

    return `
        <div class="workout-fit-compact">
            <i class="bi bi-heart-pulse" aria-hidden="true"></i>
            <span>${wName} fit:</span>
            ${fitChip}
        </div>
        ${reasons ? `<div class="workout-fit-row-reasons">${reasons}</div>` : ''}`;
}

/**
 * Render the "Workout ride" option card when PlannerService found
 * non-commute routes matching today's workout (#339).
 */
function renderWorkoutRideOption(workoutRide) {
    if (!workoutRide || !workoutRide.rides || workoutRide.rides.length === 0) return '';

    const esc = window.escapeHtml;
    const wName = esc(workoutRide.workout_name || 'Workout');
    const wType = esc(workoutRide.workout_type || '');
    const typeBadgeClass = WORKOUT_TYPE_BADGE_CLASS;

    const rideCards = workoutRide.rides.map(ride => {
        const scorePct = Math.round(ride.score * 100);
        const rating = scoreToRating(scorePct);
        // #519 — reuse the workout-fit-row-reasons caption pattern so the
        // "why this route" explanation reads the same way it does on the
        // commute hero card, instead of a bare unexplained score.
        const reasons = (ride.fit_reasons || []).map(r => esc(r)).join(' · ');
        return `
            <div class="py-1">
                <div class="d-flex align-items-center justify-content-between">
                    <div>
                        <span class="small fw-semibold">${esc(ride.name)}</span>
                        <div class="d-flex gap-2 small text-muted">
                            <span><i class="bi bi-clock" aria-hidden="true"></i> ${ride.duration_minutes} min</span>
                            <span><i class="bi bi-signpost" aria-hidden="true"></i> ${window.formatDistance(window.milesToKm(ride.distance_miles))}</span>
                            <span><i class="bi bi-graph-up" aria-hidden="true"></i> ${window.formatElevation(window.feetToMeters(ride.elevation_ft))}</span>
                        </div>
                    </div>
                    ${verdictChip(rating, `${VERDICTS[rating].word} <span class="glance-chip-num">${scorePct}</span>`)}
                </div>
                ${reasons ? `<div class="workout-fit-row-reasons">${reasons}</div>` : ''}
            </div>`;
    }).join('');

    return `
        <div class="mt-3">
            <div class="small text-muted fw-semibold mb-1">
                <i class="bi bi-bicycle me-1" aria-hidden="true"></i>Workout rides for ${wName}
                <span class="badge ${typeBadgeClass} ms-1">${wType}</span>
            </div>
            <div class="secondary-commute-card border rounded p-2">
                ${rideCards}
            </div>
        </div>`;
}

/**
 * Get weather icon based on conditions
 * Issue #116 - Visual weather icons
 */
function getWeatherIcon(conditions, temp) {
    const condition = (conditions || '').toLowerCase();
    
    // Temperature-based icons
    if (temp >= 85) return 'bi-thermometer-sun text-danger';
    if (temp <= 32) return 'bi-thermometer-snow text-primary';
    
    // Condition-based icons
    if (condition.includes('rain') || condition.includes('drizzle')) return 'bi-cloud-rain text-primary';
    if (condition.includes('snow')) return 'bi-cloud-snow text-info';
    if (condition.includes('thunder') || condition.includes('storm')) return 'bi-cloud-lightning text-warning';
    if (condition.includes('cloud') || condition.includes('overcast')) return 'bi-cloud text-secondary';
    if (condition.includes('clear') || condition.includes('sunny')) return 'bi-sun text-warning';
    if (condition.includes('fog') || condition.includes('mist')) return 'bi-cloud-fog text-muted';
    if (condition.includes('wind')) return 'bi-wind text-info';
    
    // Default
    return 'bi-cloud-sun text-primary';
}

/**
 * Get temperature color class
 * Issue #116 - Color-coded temperature ranges. `temp` is always °F (what the
 * weather APIs send); only the displayed value is converted (#672).
 */
function getTempColorClass(temp) {
    if (temp >= 85) return 'text-danger';  // Hot (red)
    if (temp >= 75) return 'text-warning'; // Warm (orange)
    if (temp >= 60) return 'text-success'; // Comfortable (green)
    if (temp >= 45) return 'text-info';    // Cool (blue)
    return 'text-primary';                  // Cold (dark blue)
}

/**
 * Get wind direction arrow
 * Issue #116 - Wind direction visualization
 */
function getWindArrow(direction) {
    const arrows = {
        'N': '↓', 'NNE': '↓', 'NE': '↙', 'ENE': '↙',
        'E': '←', 'ESE': '←', 'SE': '↖', 'SSE': '↖',
        'S': '↑', 'SSW': '↑', 'SW': '↗', 'WSW': '↗',
        'W': '→', 'WNW': '→', 'NW': '↘', 'NNW': '↘'
    };
    return arrows[direction] || '•';
}

/**
 * Get wind speed color and description
 * Issue #116 - Wind visualization. `speed` is always mph (API units).
 */
function getWindInfo(speed) {
    if (speed >= 25) return { color: 'text-danger', desc: 'Very Windy' };
    if (speed >= 15) return { color: 'text-warning', desc: 'Windy' };
    if (speed >= 8) return { color: 'text-info', desc: 'Breezy' };
    return { color: 'text-success', desc: 'Calm' };
}

/**
 * Load and display weather data in banner format
 */
async function loadWeather() {
    const container = document.getElementById('weather-banner');
    
    try {
        const weather = await window.apiClient.getWeather();
        
        if (!weather || !weather.current) {
            container.innerHTML = '<span class="opacity-75 small"><i class="bi bi-cloud-slash me-1"></i>Weather data unavailable</span>';
            return;
        }
        
        const esc = window.escapeHtml;
        const current = weather.current;
        const weatherIcon = getWeatherIcon(current.conditions, current.temperature);
        const windArrow = getWindArrow(current.wind_direction);
        const windInfo = getWindInfo(current.wind_speed);
        const severity = window.getWeatherSeverity(current); // Issue #112 - Weather severity
        // /api/weather sends °F and mph; show them in the rider's units (#672).
        const tempF = (f) => (f == null ? '—' : window.formatTemperature(window.fahrenheitToCelsius(f), 0));
        const windStr = current.wind_speed == null ? '—' : window.formatSpeed(window.mphToKmh(current.wind_speed), 0);

        const html = `
            <div class="weather-icon">
                <i class="bi ${weatherIcon}"></i>
            </div>
            <div>
                <div class="weather-temp">${tempF(current.temperature)}</div>
                <small class="opacity-90">Feels like ${tempF(current.feels_like)}</small>
            </div>
            <div class="weather-details flex-grow-1">
                <div class="weather-detail-item">
                    <span class="badge bg-${severity.color} hero-weather-badge" title="Weather severity: ${severity.label}">
                        ${severity.icon} ${severity.label}
                    </span>
                </div>
                <div class="weather-detail-item">
                    <i class="bi bi-wind"></i>
                    <span>${windStr} ${windArrow} ${esc(current.wind_direction)}</span>
                </div>
                <div class="weather-detail-item">
                    <i class="bi bi-droplet"></i>
                    <span>${current.humidity}%</span>
                </div>
                ${current.precipitation_probability ? `
                    <div class="weather-detail-item">
                        <i class="bi bi-cloud-rain"></i>
                        <span>${current.precipitation_probability}%</span>
                    </div>
                ` : ''}
                <div class="weather-detail-item">
                    <span class="comfort-badge">Score: ${current.comfort_score}/100</span>
                </div>
            </div>
            ${weather.timestamp ? `
                <div class="weather-detail-item timestamp-display opacity-80" data-timestamp="${esc(weather.timestamp)}" title="${formatAbsoluteTime(weather.timestamp)}">
                    <i class="bi bi-clock"></i>
                    <span class="timestamp-relative">${formatRelativeTime(weather.timestamp)}</span>
                </div>
            ` : ''}
        `;
        
        container.innerHTML = html;
    } catch (error) {
        console.error('Failed to load weather:', error);
        container.innerHTML = '<span class="small"><i class="bi bi-cloud-slash me-1"></i>Weather unavailable <button type="button" class="btn btn-sm ms-2 weather-retry-btn">Retry</button></span>';
        container.querySelector('.weather-retry-btn').addEventListener('click', loadWeather);
    }
}

/**
 * Determine which commute direction to show as hero based on time of day (#287).
 * Returns 'to_work', 'to_home', or 'weekend'.
 */
function getContextualDirection() {
    const now = new Date();
    const hour = now.getHours();
    const isWeekend = now.getDay() === 0 || now.getDay() === 6;
    if (isWeekend) return 'weekend';
    if (hour >= 5 && hour < 10) return 'to_work';
    if (hour >= 15 && hour < 19) return 'to_home';
    return 'off_peak';
}

function getHeroHeading(contextDir) {
    const headings = {
        to_work:  { icon: 'bi-sunrise',      label: 'Morning commute',  sub: 'To Work' },
        to_home:  { icon: 'bi-sunset',        label: 'Evening commute',  sub: 'To Home' },
        weekend:  { icon: 'bi-map',           label: 'Weekend ride',     sub: 'Suggestion' },
        off_peak: { icon: 'bi-arrow-right-circle', label: 'Next commute', sub: '' }
    };
    return headings[contextDir] || headings.off_peak;
}

/**
 * Render hero decision card (#286) from a recommendation object.
 * @param {object} rec - the recommendation to render (primary when isHero, secondary otherwise)
 * @param {boolean} isHero - true for the primary hero card
 * @param {object} [secondaryRec] - the other direction's recommendation, used only when isHero
 *        to build the "Compare routes" teaser text (#370a)
 */
function renderHeroCard(rec, isHero, secondaryRec) {
    if (!rec || rec.status !== 'success') return '';

    const esc = window.escapeHtml;
    const route = rec.route || {};
    const score = typeof rec.score === 'number' && rec.score <= 1
        ? Math.round(rec.score * 100)
        : Math.round(rec.score || 0);
    // One bucketing for the panel colour, word, icon and chip (#546) — this
    // card previously mixed three scales, so a 70 drew a green border next
    // to a cobalt thumbs-up and a cobalt score badge.
    const rating = scoreToRating(score);
    const verdict = VERDICTS[rating];
    const isExtended = rec.is_workout_extended;
    const routeName = esc(route.name || 'Route') + (isExtended ? ' <span class="text-muted fw-normal">(extended)</span>' : '');
    const confidence = esc(rec.confidence || 'Recommended');
    const weatherSummary = rec.weather_summary ? esc(rec.weather_summary) : '';
    const reasons = rec.reasons || [];
    const estMins = rec.time_impact && rec.time_impact.estimated_minutes;
    const departureTime = rec.departure_time ? esc(rec.departure_time) : null;

    // Teaser text for the "Compare routes" collapse trigger (#370a): once the return
    // direction's score is known, name it explicitly instead of a bare "Compare routes".
    const secondaryScore = (isHero && secondaryRec && secondaryRec.status === 'success' && typeof secondaryRec.score !== 'undefined')
        ? (typeof secondaryRec.score === 'number' && secondaryRec.score <= 1 ? Math.round(secondaryRec.score * 100) : Math.round(secondaryRec.score || 0))
        : null;
    const compareLabel = secondaryScore !== null
        ? `Compare directions · return ${secondaryScore}`
        : 'Compare both directions';

    const windImpact = rec.wind_impact;
    const windNote = windImpact
        ? `<span title="Wind impact on this route"><i class="bi ${esc(windImpact.icon || 'bi-wind')}" aria-hidden="true"></i>${esc(windImpact.label)}</span>`
        : '';

    const transit = rec.transit_recommendation;
    const transitBanner = transit && transit.suggested ? (() => {
        const isSevere = transit.severity === 'severe';
        const alertClass = isSevere ? 'alert-danger' : 'alert-warning';
        const icon = isSevere ? 'bi-exclamation-triangle-fill' : 'bi-bus-front-fill';
        const url = transit.transit_url || 'https://www.google.com/maps?travelmode=transit';
        return `
            <div class="alert ${alertClass} py-2 px-3 mt-3 mb-0 d-flex align-items-start gap-2" role="alert">
                <i class="bi ${icon} mt-1 flex-shrink-0"></i>
                <div class="flex-grow-1 small">
                    <strong>${isSevere ? 'Conditions unsafe for cycling.' : 'Consider transit today.'}</strong>
                    ${transit.reason ? ` ${esc(transit.reason)}.` : ''}
                    <a href="${esc(url)}" target="_blank" rel="noopener noreferrer" class="d-block mt-1">
                        <i class="bi bi-box-arrow-up-right me-1"></i>Open transit planner
                    </a>
                </div>
            </div>`;
    })() : '';

    if (isHero) {
        // Glance panel (Brand Book §Glance layer): the verdict as colour +
        // word + icon, the score as the one big number, the route under it.
        // Secondary facts drop to LABEL / value cells below the panel.
        const cell = (label, value) => `
            <div class="glance-cell">
                <div class="glance-label">${label}</div>
                <div class="glance-value">${value}</div>
            </div>`;
        const conditions = [
            weatherSummary ? `<span><i class="bi bi-cloud-sun" aria-hidden="true"></i>${weatherSummary}</span>` : '',
            windNote,
            `<span class="badge bg-secondary">${confidence}</span>`,
        ].filter(Boolean).join('');
        return `
            <div class="hero-decision-card">
                <div class="glance-panel verdict-${rating}" role="status"
                     aria-label="${verdict.word}: ${esc(route.name || 'Route')}, match score ${score} of 100">
                    <div class="glance-panel-main">
                        <div class="glance-word"><i class="bi ${verdict.icon}" aria-hidden="true"></i>${verdict.word}</div>
                        <div class="glance-sub hero-route-name">${routeName}</div>
                    </div>
                    <div class="glance-figure" aria-hidden="true">
                        <span class="glance-num">${score}</span><span class="glance-unit">match</span>
                    </div>
                </div>
                <div class="hero-conditions">${conditions}</div>
                <div class="glance-cells">
                    ${cell('Distance', route.distance ? esc(window.formatDistance(route.distance)) : '—')}
                    ${cell('Climb', route.elevation != null ? esc(window.formatElevation(route.elevation)) : '—')}
                    ${departureTime ? cell('Leave', departureTime) : ''}
                    ${estMins ? cell('Ride time', `${estMins}<span class="glance-unit">min</span>`) : ''}
                </div>
                ${reasons.length ? `
                    <div class="glance-label hero-reasons-label">Why this route</div>
                    <ul class="hero-reasons">
                        ${reasons.map(r => `<li>${esc(r)}</li>`).join('')}
                    </ul>
                ` : ''}
                ${renderWorkoutFitRow(rec)}
                ${transitBanner}
                <div class="hero-actions">
                    ${route.id ? `
                    <a href="route-detail.html?id=${encodeURIComponent(route.id)}" class="btn btn-cta btn-sm">
                        <i class="bi bi-map" aria-hidden="true"></i>View route
                    </a>` : ''}
                    <button type="button" class="btn btn-outline-secondary btn-sm commute-compare-toggle"
                            data-bs-toggle="collapse" data-bs-target="#commute-detail"
                            aria-expanded="false" aria-controls="commute-detail">
                        <i class="bi bi-list-ul" aria-hidden="true"></i>${compareLabel}
                        <i class="bi bi-chevron-down commute-chevron" aria-hidden="true"></i>
                    </button>
                </div>
            </div>`;
    }

    // Compact secondary card with optional workout fit annotation (Design B §3)
    return `
        <div class="secondary-commute-card border rounded p-2 mt-3">
            <div class="d-flex align-items-center justify-content-between gap-2">
                <span class="small fw-semibold text-truncate">${routeName}</span>
                ${verdictChip(rating, `${verdict.word} <span class="glance-chip-num">${score}</span>`)}
            </div>
            ${weatherSummary ? `<div class="small text-muted mt-1">${weatherSummary}</div>` : ''}
            <div class="d-flex gap-3 mt-1 small text-muted">
                ${estMins ? `<span><i class="bi bi-clock"></i> ${estMins} min</span>` : ''}
                <span><i class="bi bi-signpost"></i> ${route.distance ? window.formatDistance(route.distance) : '—'}</span>
            </div>
            ${renderWorkoutFitCompact(rec)}
        </div>`;
}

/**
 * Load and display commute recommendation as Hero Decision Card (#286, #287).
 */
async function loadRecommendation() {
    const container = document.getElementById('commute-recommendation');

    try {
        const data = await window.apiClient.fetch('/commute');

        if (data.status !== 'success' || (!data.to_work && !data.to_home)) {
            container.innerHTML = window.renderEmptyState('No commute recommendations yet.', 'Run analysis to generate route recommendations.', 'bi-signpost-2');
            return;
        }

        const contextDir = getContextualDirection();
        const heading = getHeroHeading(contextDir);

        let primary, secondary, primaryLabel, secondaryLabel;
        if (contextDir === 'to_home') {
            primary = data.to_home;
            secondary = data.to_work;
            primaryLabel = 'To Home';
            secondaryLabel = 'To Work (later)';
        } else {
            primary = data.to_work;
            secondary = data.to_home;
            primaryLabel = contextDir === 'weekend' ? 'Suggested' : 'To Work';
            secondaryLabel = 'To Home';
        }

        let html = `
            <div class="hero-card-context mb-2 small text-muted fw-semibold">
                <i class="bi ${heading.icon} me-1"></i>${heading.label}
                ${heading.sub ? `<span class="ms-1">· ${heading.sub}</span>` : ''}
            </div>`;

        // #519 — a scheduled workout with no commute to attach to (e.g. a
        // weekend Endurance ride) shouldn't leave the hero position empty
        // with the workout-ride recommendation nested below it; that
        // recommendation *is* the day's most time-urgent decision, so it
        // takes the hero slot instead (Design Principles §2, time-urgency
        // ordering). When a commute exists, current placement (workout-ride
        // below the commute hero) stays — the commute is still more urgent.
        const noCommuteToday = primary.status !== 'success' && (!secondary || secondary.status !== 'success');

        if (noCommuteToday && data.workout_ride) {
            html += renderWorkoutRideOption(data.workout_ride);
        } else {
            html += renderHeroCard(primary, true, secondary);

            if (secondary && secondary.status === 'success') {
                html += `
                    <div class="secondary-label small text-muted mt-3 mb-1">
                        <i class="bi bi-arrow-return-right me-1"></i>${secondaryLabel}
                    </div>`;
                html += renderHeroCard(secondary, false);
            }

            if (data.workout_ride) {
                html += renderWorkoutRideOption(data.workout_ride);
            }
        }

        container.innerHTML = html;
    } catch (error) {
        console.error('Failed to load commute recommendations:', error);
        window.renderErrorStateInto(container, 'Commute recommendations unavailable.', { retry: loadRecommendation });
    }
}

/**
 * Load Route Status panel with per-route condition summary (#289).
 * Mobile: panel is hidden when fewer than 2 routes (not worth showing).
 */
async function loadRouteStatus() {
    const container = document.getElementById('route-status-panel');
    if (!container) return;

    try {
        const data = await window.apiClient.fetch('/routes/status');

        if (data.status !== 'success' || !data.routes || data.routes.length === 0) {
            container.innerHTML = window.renderEmptyState('No route data.', 'Sync Strava to see route conditions.', 'bi-map');
            return;
        }

        const esc = window.escapeHtml;
        function routeStatusRow(route) {
            // `??`, not `||`: a condition score of 0 is the worst rating,
            // not "missing", and must not render as "Good" (#675).
            const score = route.condition_score ?? 75;
            const rating = scoreToRating(score);
            const colorClass = `route-status-icon-${rating}`;
            const icon = VERDICTS[rating].icon;
            const name = esc((route.name || 'Route').slice(0, 22));
            return `
                <div class="route-status-row d-flex align-items-center gap-2 py-1">
                    <span class="small text-truncate route-name-truncate">${name}</span>
                    <i class="bi ${icon} route-status-icon ${colorClass}"></i>
                    <span class="small text-muted">${esc(route.condition_note || 'Clear')}</span>
                </div>`;
        }

        const rows = data.routes.map(routeStatusRow).join('');
        const count = data.routes.length;
        // Mobile: collapsed behind a labeled summary toggle with a count, expanded on tap (#370b).
        // Teaser-before-collapse per DESIGN_PRINCIPLES.md §2 — never a bare chevron.
        const html = `
            <button type="button" class="route-status-summary-toggle btn btn-link text-decoration-none d-flex d-md-none w-100 align-items-center gap-2 px-0"
                    aria-expanded="false" aria-controls="route-status-rows">
                <i class="bi bi-map" aria-hidden="true"></i>
                <span class="small fw-semibold text-body">Show all route conditions (${count})</span>
                <i class="bi bi-chevron-down ms-auto route-status-chevron" aria-hidden="true"></i>
            </button>
            <div id="route-status-rows" class="route-status-rows">
                ${rows}
                <div class="mt-2">
                    <a href="/routes.html" class="small text-muted">All Routes →</a>
                </div>
            </div>`;
        container.innerHTML = html;

        const toggle = container.querySelector('.route-status-summary-toggle');
        const fullRows = container.querySelector('.route-status-rows');
        if (toggle && fullRows) {
            toggle.addEventListener('click', () => {
                const expanded = toggle.getAttribute('aria-expanded') === 'true';
                toggle.setAttribute('aria-expanded', String(!expanded));
                fullRows.classList.toggle('route-status-rows-open', !expanded);
                toggle.querySelector('span').textContent = expanded
                    ? `Show all route conditions (${count})`
                    : 'Hide route conditions';
            });
        }
    } catch (error) {
        console.error('Failed to load route status:', error);
        window.renderErrorStateInto(container, 'Route status unavailable.', { small: true, retry: loadRouteStatus });
    }
}

/**
 * Weather-fit badge class for a long ride day, sharing the same three
 * semantic tiers (success/warning/danger) the rest of the dashboard uses —
 * mirrors PlannerService's own 'favorable'/'neutral'/'unfavorable' buckets.
 */
function longRideFitRating(favorability) {
    return favorability === 'favorable' ? 'good'
         : favorability === 'unfavorable' ? 'bad'
         : 'warn';
}

/** Wind speed in the user's preferred unit, matching window.formatDistance's convention. */
function formatWindKph(kph) {
    if (kph == null) return null;
    return window.formatSpeed(kph, 0);
}

/**
 * Render one day of the long ride planner — the best-scoring ride for that
 * date, its weather fit, and (per Design Principles §2) wind/precipitation
 * alongside temperature rather than temperature alone, shown even at zero
 * since this is a single-instance card per day, not a repeated hourly cell.
 */
function renderLongRideDay(dayRec, isPrimary) {
    const esc = window.escapeHtml;
    const ride = dayRec.best_ride;
    const weather = ride.weather || {};
    const favorability = weather.cycling_favorability || 'neutral';
    const fitLabel = favorability.charAt(0).toUpperCase() + favorability.slice(1);
    const dayLabel = new Date(dayRec.date + 'T00:00:00')
        .toLocaleDateString(undefined, { weekday: 'long', month: 'short', day: 'numeric' });

    const windStr = formatWindKph(weather.wind_speed_kph);
    const precipMm = weather.precipitation_mm;
    const precipStr = precipMm != null
        ? (precipMm > 0 ? `${precipMm.toFixed(1)} mm rain` : 'No rain expected')
        : null;

    return `
        <div class="${isPrimary ? '' : 'secondary-commute-card border rounded p-2 mt-2'}">
            <div class="d-flex align-items-center justify-content-between flex-wrap gap-1">
                <span class="${isPrimary ? 'hero-route-name' : 'small fw-semibold'}">
                    <i class="bi bi-calendar-check me-1"></i>${esc(dayLabel)}
                </span>
                ${verdictChip(longRideFitRating(favorability), fitLabel)}
            </div>
            <div class="${isPrimary ? '' : 'small'} mt-1">${esc(ride.name || 'Ride')}</div>
            <div class="hero-meta small text-muted mt-1">
                <span><i class="bi bi-signpost"></i> ${window.formatDistance(ride.distance)}</span>
                <span class="ms-3"><i class="bi bi-clock"></i> ${window.formatDuration(ride.duration * 60)}</span>
                <span class="ms-3"><i class="bi bi-graph-up"></i> ${window.formatElevation(ride.elevation)}</span>
            </div>
            ${weather.temperature_c != null ? `
            <div class="small text-muted mt-1">
                <i class="bi bi-cloud-sun me-1"></i>${window.formatTemperature(weather.temperature_c)}
                ${windStr ? ` &middot; <i class="bi bi-wind ms-1 me-1"></i>${windStr}` : ''}
                ${precipStr ? ` &middot; <i class="bi bi-cloud-rain ms-1 me-1"></i>${esc(precipStr)}` : ''}
            </div>` : ''}
        </div>`;
}

/**
 * Load and display the week-ahead long ride recommendation (#596) — the
 * PlannerService.get_recommendations() surface that had a backend and API
 * client but no UI since its old frontend was deleted as dead code in
 * commit 250c9aa (#282's Smart Static cleanup). Multi-day planning content,
 * so this loads alongside the other dashboard cards but renders below the
 * same-day commute hero per the time-urgency ordering principle.
 */
async function loadLongRideRecommendation() {
    const container = document.getElementById('long-ride-recommendation');
    if (!container) return;

    try {
        const data = await window.apiClient.getLongRideRecommendations({ forecastDays: 7 });

        const days = (data.recommendations || []).filter(d => d.best_ride);
        if (data.status === 'error' || days.length === 0) {
            container.innerHTML = window.renderEmptyState(
                data.message || 'No long rides found in your history yet.',
                `Rides between ${window.formatDistance(window.milesToKm(30), 0)} and ${window.formatDistance(window.milesToKm(100), 0)} show up here once logged.`,
                'bi-bicycle'
            );
            return;
        }

        const bestDayRec = days.find(d => d.date === data.best_day) || days[0];
        const otherDays = days.filter(d => d !== bestDayRec);

        // Teaser-before-collapse per Design Principles §2 — the toggle always
        // carries a count, never a bare chevron (mirrors commute-compare-toggle
        // and the route-status-summary-toggle above).
        container.innerHTML = `
            ${renderLongRideDay(bestDayRec, true)}
            ${otherDays.length ? `
                <div class="mt-2">
                    <button type="button" class="btn btn-outline-secondary btn-sm long-ride-toggle"
                            data-bs-toggle="collapse" data-bs-target="#long-ride-other-days"
                            aria-expanded="false" aria-controls="long-ride-other-days">
                        <i class="bi bi-calendar-week"></i> ${otherDays.length} more day${otherDays.length === 1 ? '' : 's'} this week
                        <i class="bi bi-chevron-down ms-1 long-ride-chevron"></i>
                    </button>
                </div>
                <div class="collapse mt-2" id="long-ride-other-days">
                    ${otherDays.map(d => renderLongRideDay(d, false)).join('')}
                </div>
            ` : ''}`;
    } catch (error) {
        console.error('Failed to load long ride recommendation:', error);
        window.renderErrorStateInto(container, 'Long ride recommendation unavailable.', { retry: loadLongRideRecommendation });
    }
}

async function loadHourlyForecast() {
    const container = document.getElementById('hourly-forecast');
    if (!container) return;

    try {
        const data = await window.apiClient.getHourlyForecast();

        if (data.status !== 'success' || !data.hours || data.hours.length === 0) {
            container.innerHTML = window.renderEmptyState('Hourly forecast unavailable.', '', 'bi-clock');
            return;
        }

        const esc = window.escapeHtml;
        const HIGHLIGHT_HOURS = new Set([6,7,8, 15,16,17, 18,19,20]);

        const hourCells = data.hours
            .filter(h => h.hour >= 6)
            .map(h => {
            const tempClass = getTempColorClass(h.temp_f);
            const windInfo = getWindInfo(h.wind_speed_mph);
            const precipColor = h.precipitation_prob >= 60 ? 'text-danger'
                              : h.precipitation_prob >= 30 ? 'text-warning'
                              : 'text-muted';
            const highlightClass = HIGHLIGHT_HOURS.has(h.hour) ? 'hourly-commute' : '';

            return `
                <div class="hourly-cell ${highlightClass}">
                    <div class="hourly-time">${esc(h.time)}</div>
                    <div class="hourly-temp ${tempClass}">${Math.round(window.convertTempF(h.temp_f))}°</div>
                    <div class="hourly-wind ${windInfo.color}" title="Wind (${window.getSpeedUnit()})">
                        <i class="bi bi-wind" aria-hidden="true"></i> ${Math.round(window.convertSpeedMph(h.wind_speed_mph))}
                    </div>
                    ${h.precipitation_prob > 0
                        ? `<div class="hourly-precip ${precipColor}"><i class="bi bi-droplet" aria-hidden="true"></i> ${h.precipitation_prob}%</div>`
                        : '<div class="hourly-precip text-muted">-</div>'}
                </div>`;
        }).join('');

        container.innerHTML = `<div class="hourly-strip">${hourCells}</div>`;
    } catch (error) {
        console.error('Failed to load hourly forecast:', error);
        window.renderErrorStateInto(container, 'Hourly forecast unavailable.', { small: true, retry: loadHourlyForecast });
    }
}

/**
 * Snapshot what the rider has opened or picked on the dashboard, so a
 * background refresh (which re-renders every card) can put it back (#675).
 */
function captureDashboardViewState() {
    const selected = document.querySelector('.workout-option-card.active');
    const routeStatusToggle = document.querySelector('.route-status-summary-toggle');
    return {
        openCollapses: Array.from(document.querySelectorAll('.collapse.show[id]')).map(el => el.id),
        routeStatusOpen: !!routeStatusToggle && routeStatusToggle.getAttribute('aria-expanded') === 'true',
        workoutOption: selected ? selected.dataset.option : null,
    };
}

function restoreDashboardViewState(state) {
    if (!state) return;
    state.openCollapses.forEach(id => {
        const el = document.getElementById(id);
        if (!el || el.classList.contains('show')) return;
        // Bootstrap's Collapse reads its open state from the `show` class,
        // so setting it (and the triggers' aria) is enough for the next tap
        // to close it again.
        el.classList.add('show');
        document.querySelectorAll(`[data-bs-target="#${id}"]`).forEach(trigger => {
            trigger.classList.remove('collapsed');
            trigger.setAttribute('aria-expanded', 'true');
        });
    });
    if (state.routeStatusOpen) {
        const toggle = document.querySelector('.route-status-summary-toggle');
        if (toggle && toggle.getAttribute('aria-expanded') !== 'true') toggle.click();
    }
    if (state.workoutOption) {
        const strip = document.getElementById('workout-strip');
        const card = strip && strip.querySelector(`.workout-option-card[data-option="${state.workoutOption}"]`);
        if (card) selectWorkoutOptionCard(strip, card);
    }
}

/**
 * Initialize dashboard on page load (moved from inline <script> in
 * index.html so CSP script-src can drop 'unsafe-inline' — #475).
 */
document.addEventListener('DOMContentLoaded', async () => {
    console.log('[OK] Dashboard initializing...');

    // Refresh every 5 minutes while the tab is visible. A background tab
    // skips the poll (it fans out to ~7 endpoints) and instead catches up
    // as soon as it's shown again if a refresh came due while hidden.
    // A refresh never overlaps one still running (a slow endpoint plus a
    // visibilitychange could fire two), and it re-opens whatever the rider
    // had expanded instead of collapsing it under them (#675).
    const REFRESH_MS = 5 * 60 * 1000;
    let lastRefresh = Date.now();
    let inFlight = null;
    const refresh = () => {
        if (inFlight) return inFlight;
        lastRefresh = Date.now();
        const state = captureDashboardViewState();
        inFlight = loadDashboard()
            .then(() => restoreDashboardViewState(state))
            .finally(() => { inFlight = null; });
        return inFlight;
    };

    // Load dashboard data
    inFlight = loadDashboard().finally(() => { inFlight = null; });
    await inFlight;

    setInterval(() => {
        if (!document.hidden) refresh();
    }, REFRESH_MS);
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden && Date.now() - lastRefresh >= REFRESH_MS) refresh();
    });

    console.log('[OK] Dashboard initialized');
});
