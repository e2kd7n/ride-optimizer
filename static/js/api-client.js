/**
 * API Client for Ride Optimizer Smart Static Architecture
 * Handles all API communication with error handling and retry logic
 */

// One CSRF token per page and base URL, shared by every APIClient instance
// (#671): Explore and Reports each built several clients, and every one
// fetched /api/csrf-token in its constructor.
const _csrfShared = new Map();  // baseURL -> { token, ready }

class APIClient {
    constructor(baseURL = '/api') {
        this.baseURL = baseURL;
        this.retryAttempts = 3;
        this.retryDelay = 1000; // ms
        this.timeout = 10000; // 10 second timeout
        if (!_csrfShared.has(baseURL)) {
            const shared = { token: null, ready: null };
            _csrfShared.set(baseURL, shared);
            shared.ready = this._fetchCsrfToken();
        }
    }

    get _csrfToken() { return _csrfShared.get(this.baseURL).token; }

    get _csrfReady() { return _csrfShared.get(this.baseURL).ready; }

    set _csrfReady(promise) { _csrfShared.get(this.baseURL).ready = promise; }

    async _fetchCsrfToken() {
        const shared = _csrfShared.get(this.baseURL);
        try {
            const response = await fetch(`${this.baseURL}/csrf-token`);
            if (response.ok) {
                const data = await response.json();
                shared.token = data.csrf_token;
            }
        } catch (e) {
            // Non-fatal: SameSite=Lax cookies still protect against cross-origin mutations
        }
    }

    /**
     * Map HTTP status codes to user-friendly messages
     */
    getErrorMessage(status, error) {
        const messages = {
            400: 'Invalid request. Please check your input.',
            401: 'Authentication required. Please log in.',
            403: 'Access denied. You do not have permission.',
            404: 'Data not found. The requested resource does not exist.',
            408: 'Request timeout. Please try again.',
            429: 'Too many requests. Please wait a moment.',
            500: 'Server error. Please try again later.',
            502: 'Bad gateway. The server is temporarily unavailable.',
            503: 'Service temporarily unavailable. Please try again later.',
            504: 'Gateway timeout. The server took too long to respond.'
        };

        if (status && messages[status]) {
            return messages[status];
        }

        // Network errors
        if (error && error.name === 'TypeError' && error.message.includes('fetch')) {
            return 'Unable to connect. Please check your internet connection.';
        }

        if (error && error.name === 'AbortError') {
            return 'Request timeout. The server took too long to respond.';
        }

        return 'An unexpected error occurred. Please try again.';
    }

    /**
     * Generic fetch wrapper with error handling and retry logic.
     *
     * A mutation (POST/PUT/DELETE/PATCH) is not retried after a timeout,
     * network error or 5xx unless the caller passes `maxAttempts` (#671): the
     * server may still be working on it, and a retry would start a second
     * analysis, save a duplicate plan or spend more ORS quota. It is still
     * retried after a 429 (the server refused it unprocessed) and once after
     * a rejected CSRF token.
     */
    async fetch(endpoint, options = {}) {
        const { timeoutMs, onRetry, maxAttempts, ...fetchOptions } = options;
        let attempts = maxAttempts || this.retryAttempts;
        const url = `${this.baseURL}${endpoint}`;
        const method = (fetchOptions.method || 'GET').toUpperCase();
        const isMutation = ['POST', 'PUT', 'DELETE', 'PATCH'].includes(method);
        const retryUnprocessedOnly = isMutation && !maxAttempts;
        let csrfRefreshed = false;

        // Ensure CSRF token is ready before any state-changing request
        if (isMutation) {
            await this._csrfReady;
        }

        let lastError;
        let lastStatus;

        for (let attempt = 0; attempt < attempts; attempt++) {
            const controller = new AbortController();
            const timeoutId = setTimeout(() => controller.abort(), timeoutMs || this.timeout);

            try {
                const response = await fetch(url, {
                    ...fetchOptions,
                    headers: {
                        'Content-Type': 'application/json',
                        ...(isMutation && this._csrfToken ? { 'X-CSRFToken': this._csrfToken } : {}),
                        ...fetchOptions.headers
                    },
                    signal: controller.signal
                });

                clearTimeout(timeoutId);
                lastStatus = response.status;

                if (!response.ok) {
                    let serverMessage = null;
                    try {
                        const body = await response.json();
                        serverMessage = body.error || body.message || null;
                    } catch (_) {}
                    const errorMessage = serverMessage || this.getErrorMessage(response.status);
                    const error = new Error(errorMessage);
                    error.status = response.status;
                    error.statusText = response.statusText;
                    // #580 — capture the server's Retry-After on a 429 so the
                    // retry loop below can honor it instead of guessing with
                    // blind exponential backoff. Accepts either delta-seconds
                    // (the usual rate-limit form) or an HTTP-date value;
                    // absent/unparseable leaves retryAfterMs unset and the
                    // caller falls back to exponential backoff.
                    if (response.status === 429) {
                        const retryAfterHeader = response.headers.get('Retry-After');
                        if (retryAfterHeader) {
                            const seconds = Number(retryAfterHeader);
                            if (Number.isFinite(seconds) && seconds >= 0) {
                                error.retryAfterMs = seconds * 1000;
                            } else {
                                const dateMs = Date.parse(retryAfterHeader);
                                if (!Number.isNaN(dateMs)) {
                                    error.retryAfterMs = Math.max(0, dateMs - Date.now());
                                }
                            }
                        }
                    }
                    throw error;
                }

                const data = await response.json();
                
                // Log successful retry if not first attempt
                if (attempt > 0) {
                    console.log(`✓ Request succeeded on attempt ${attempt + 1}`);
                }
                
                return data;
            } catch (error) {
                clearTimeout(timeoutId);
                lastError = error;
                
                // Log error details for debugging
                console.error(`API request failed (attempt ${attempt + 1}/${attempts}):`, {
                    endpoint,
                    error: error.message,
                    status: error.status
                });
                
                // A CSRF failure is very likely a stale/missing session token
                // (e.g. the initial /api/csrf-token fetch got served from
                // browser cache instead of hitting the server — see
                // core_bp.py's Cache-Control: no-store) rather than a real
                // client error. Refresh the token and retry once before
                // giving up, instead of surfacing a dead-end "Invalid
                // request" to the user for something a silent retry fixes.
                if (error.status === 400 && isMutation && !csrfRefreshed && /csrf/i.test(error.message)) {
                    console.warn('CSRF token rejected — refreshing and retrying once');
                    csrfRefreshed = true;
                    attempts += 1;  // the refresh retry doesn't use up a normal attempt
                    this._csrfReady = this._fetchCsrfToken();
                    await this._csrfReady;
                    continue;
                }

                // #671: a mutation the server may already be processing is
                // not repeated unless the caller opted in with maxAttempts.
                if (retryUnprocessedOnly && error.status !== 429) {
                    throw error;
                }

                // Don't retry on client errors (4xx) except 408 (timeout) and 429 (rate limit)
                if (error.status && error.status >= 400 && error.status < 500) {
                    if (error.status !== 408 && error.status !== 429) {
                        throw error;
                    }
                }
                // 502/503/504 are transient gateway/availability errors (proxy
                // restart, cold start) — retry those. Plain 500 is treated as
                // a deterministic failure (misconfiguration, a real bug) and
                // still fails fast.
                if (error.status === 500) {
                    throw error;
                }
                
                // If this was the last attempt, throw the error
                if (attempt === attempts - 1) {
                    throw error;
                }
                
                // #580 — a 429 with a Retry-After header waits exactly as
                // long as the server asked; otherwise fall back to the
                // existing exponential backoff (1s, 2s, 4s).
                const delay = (error.status === 429 && typeof error.retryAfterMs === 'number')
                    ? error.retryAfterMs
                    : this.retryDelay * Math.pow(2, attempt);
                console.log(`Retrying in ${delay}ms...`);

                // #563 — let a caller surface retry progress in its own UI
                // (e.g. explore.js's coverage status line) without this
                // generic fetch wrapper knowing anything about DOM elements
                // or endpoint-specific response shapes. 1-indexed attempt
                // numbers: this is the attempt about to start.
                if (typeof onRetry === 'function') {
                    onRetry(attempt + 2, attempts);
                }

                await this.sleep(delay);
            }
        }

        throw lastError;
    }

    /**
     * Sleep utility for retry delays
     */
    sleep(ms) {
        return new Promise(resolve => setTimeout(resolve, ms));
    }

    /**
     * Get current weather data
     */
    async getWeather() {
        return this.fetch('/weather');
    }

    async getForecast() {
        return this.fetch('/weather/forecast');
    }

    async getHourlyForecast() {
        return this.fetch('/weather/hourly');
    }

    /**
     * Get next commute recommendation
     */
    async getRecommendation() {
        return this.fetch('/recommendation');
    }

    /**
     * Get cached-activity summary stats, including avg_speed_mph — used to
     * convert a rider's duration target into a distance budget (#490).
     */
    async getStats() {
        return this.fetch('/stats');
    }

    /**
     * Get all routes with optional filters
     */
    async getRoutes(filters = {}) {
        const params = new URLSearchParams();
        
        if (filters.favorite !== undefined) {
            params.append('favorite', filters.favorite);
        }
        if (filters.sport_type) {
            params.append('sport_type', filters.sport_type);
        }
        if (filters.min_distance) {
            params.append('min_distance', filters.min_distance);
        }
        if (filters.max_distance) {
            params.append('max_distance', filters.max_distance);
        }

        const queryString = params.toString();
        const endpoint = queryString ? `/routes?${queryString}` : '/routes';
        
        return this.fetch(endpoint);
    }

    /**
     * Get route details by route ID
     */
    async getRouteDetails(routeId, routeType = null) {
        const params = new URLSearchParams();

        if (routeType) {
            params.append('type', routeType);
        }

        const queryString = params.toString();
        const endpoint = queryString
            ? `/routes/${encodeURIComponent(routeId)}?${queryString}`
            : `/routes/${encodeURIComponent(routeId)}`;

        return this.fetch(endpoint);
    }

    /**
     * Get Strava OAuth connection status
     */
    async getStravaStatus() {
        return this.fetch('/strava/status');
    }

    /**
     * Get local activity cache stats (count, date range, size, age)
     */
    async getCacheInfo() {
        return this.fetch('/cache-info');
    }

    /**
     * Trigger a background analysis run.
     * @param {Object} options
     * @param {boolean} options.fetchNew  true = pull from Strava first; false = reanalyze cache only
     */
    async triggerAnalysis(options = {}) {
        const body = { fetch_new: options.fetchNew || false };
        if (options.afterDate) body.after_date = options.afterDate;
        if (options.beforeDate) body.before_date = options.beforeDate;
        return this.fetch('/analyze', {
            method: 'POST',
            body: JSON.stringify(body),
        });
    }

    /**
     * Poll the current analysis job status
     */
    async getAnalysisStatus() {
        return this.fetch('/analyze/status');
    }

    // ── TrainerRoad ────────────────────────────────────────────

    async getTrainerRoadStatus() {
        return this.fetch('/trainerroad/status');
    }

    async connectTrainerRoad(feedUrl) {
        return this.fetch('/trainerroad/connect', {
            method: 'POST',
            body: JSON.stringify({ feed_url: feedUrl }),
        });
    }

    async syncTrainerRoad() {
        return this.fetch('/trainerroad/sync', { method: 'POST' });
    }

    async disconnectTrainerRoad() {
        return this.fetch('/trainerroad/disconnect', { method: 'POST' });
    }

    async getTrainerRoadWorkouts() {
        return this.fetch('/trainerroad/workouts');
    }

    async getTrainerRoadToday() {
        return this.fetch('/trainerroad/today');
    }

    // ── Exploration / Coverage ───────────────────────────────

    async getTileCoverage(bounds = null, zoom = null, onRetry = null) {
        // #563 — this used to allow 45s per attempt, so 3 stacked retries on
        // a hung backend meant a 138s silent hang. The backend now has a
        // stale-serving fast path for the coverage endpoint (fresh data,
        // stale-but-immediate data, or a fast clean error), so a real
        // response — of any of those three kinds — should land well inside
        // this window; a much shorter timeout here just means "give up and
        // retry" happens promptly instead of 3x45s later.
        const timeoutMs = 12000;
        const params = new URLSearchParams();
        if (bounds) {
            params.set('south', bounds.south);
            params.set('west', bounds.west);
            params.set('north', bounds.north);
            params.set('east', bounds.east);
        }
        if (zoom) params.set('zoom', zoom);
        const qs = params.toString();
        return this.fetch(`/exploration/tiles${qs ? '?' + qs : ''}`, { timeoutMs, onRetry });
    }

    /**
     * The rider's yard and übersquadrat at one zoom (14 or 17), over the full
     * ride history (#637). Served from memory once the server has prewarmed
     * it; the first computation after a restart can take a few seconds at
     * zoom 17 on the Pi, hence the longer timeout.
     */
    async getAchievements(zoom) {
        return this.fetch(`/exploration/achievements?zoom=${encodeURIComponent(zoom)}`, { timeoutMs: 30000 });
    }

    /** Query string for an objective endpoint: zoom + [south, west, north, east]. */
    _objectiveParams(zoom, bounds, extra = {}) {
        const [south, west, north, east] = bounds;
        const params = new URLSearchParams({
            zoom: String(zoom),
            south: south.toFixed(5), west: west.toFixed(5), north: north.toFixed(5), east: east.toFixed(5),
        });
        for (const [k, v] of Object.entries(extra)) if (v != null) params.set(k, String(v));
        return params.toString();
    }

    /**
     * Next-size übersquadrat squares near `bounds` (#638), from the full ride
     * history, each with its missing tiles. `start` ({lat, lon}) breaks ties
     * by distance. Same timeout as getAchievements: the first call after a
     * restart may compute the achievements.
     */
    async getUbersquadratCandidates(zoom, bounds, start = null) {
        const qs = this._objectiveParams(zoom, bounds, start ? { lat: start.lat.toFixed(5), lon: start.lon.toFixed(5) } : {});
        return this.fetch(`/exploration/ubersquadrat-candidates?${qs}`, { timeoutMs: 30000 });
    }

    /**
     * Interior tiles near `bounds` labelled by component, with full-history
     * component sizes (#639) — what the "Grow yard" scorer needs.
     */
    async getYardComponents(zoom, bounds) {
        return this.fetch(`/exploration/yard-components?${this._objectiveParams(zoom, bounds)}`, { timeoutMs: 30000 });
    }

    /**
     * Open-water tiles for one bbox or an array of bboxes, all in one
     * request (#604) — the backend fetches/caches water per snapped grid
     * cell itself, so the caller shouldn't multiply requests by box count.
     * The lookup is CPU- and Overpass-bound and can legitimately take tens
     * of seconds on a cold cache, so it gets a timeout above the backend's
     * own fetch budget and a single attempt: retrying a request that has
     * already timed out only queues more work behind the Pi's few threads
     * while the abandoned one keeps running server-side.
     */
    async getRoadlessTiles(boxes, zoom) {
        const list = Array.isArray(boxes) ? boxes : [boxes];
        const params = new URLSearchParams({
            boxes: list.map(b => [b.south, b.west, b.north, b.east].map(v => v.toFixed(5)).join(',')).join(';'),
        });
        if (zoom) params.set('zoom', zoom);
        return this.fetch(`/exploration/roadless-tiles?${params}`, { timeoutMs: 60000, maxAttempts: 1 });
    }

    async invalidateCoverageCache() {
        return this.fetch('/exploration/invalidate', { method: 'POST' });
    }

    async getExplorationRoute({ waypoints, surfacePreference = 'any', exclude, bounds } = {}) {
        // Route computation involves a live ORS call; allow generous timeout.
        const body = { waypoints, surface_preference: surfacePreference };
        if (exclude) body.exclude = exclude;
        // Rider-drawn area the route must stay inside: a box
        // [south, west, north, east] or a polygon [[lat, lon], ...]. A
        // polygon is sent as `polygon` along with its enclosing box.
        if (bounds && Array.isArray(bounds[0])) {
            const lats = bounds.map(p => p[0]), lons = bounds.map(p => p[1]);
            body.polygon = bounds;
            body.bounds = [Math.min(...lats), Math.min(...lons), Math.max(...lats), Math.max(...lons)];
        } else if (bounds) {
            body.bounds = bounds;
        }
        return this.fetch('/exploration/route', {
            method: 'POST',
            timeoutMs: 60000,
            body: JSON.stringify(body),
        });
    }

    /**
     * Check which planned tiles a route's actual road-route coordinates
     * really cross (#493) — planned claim corners can be snapped to a road
     * that never enters the tile, so this re-verifies against ground truth
     * before the UI highlights a tile as claimed.
     */
    async verifyTileClaims({ coordinates, tiles } = {}) {
        return this.fetch('/exploration/verify-tiles', {
            method: 'POST',
            body: JSON.stringify({ coordinates, tiles }),
            // Read-only computation sent as POST: safe to retry (#671).
            maxAttempts: this.retryAttempts,
        });
    }

    /**
     * Find every tile a route's actual road-route coordinates cross that
     * isn't already covered by a past activity (#493 follow-up) — unlike
     * verifyTileClaims, this isn't limited to a pre-planned candidate list,
     * so tiles picked up incidentally (distance-refinement detours,
     * road-snap drift) are still counted.
     */
    async findNewTiles({ coordinates } = {}) {
        return this.fetch('/exploration/new-tiles', {
            method: 'POST',
            body: JSON.stringify({ coordinates }),
            // Read-only computation sent as POST: safe to retry (#671).
            maxAttempts: this.retryAttempts,
        });
    }

    /**
     * How a plotted route's claimed tiles ([{x, y, zoom}]) would change the
     * rider's yard and übersquadrat at each zoom, over the full ride history
     * (#640). The first call after a restart may compute the achievements,
     * hence the longer timeout (same as getAchievements).
     */
    async getAchievementDelta(tiles) {
        return this.fetch('/exploration/achievement-delta', {
            method: 'POST',
            body: JSON.stringify({ tiles }),
            timeoutMs: 30000,
            // Read-only computation sent as POST: safe to retry (#671).
            maxAttempts: this.retryAttempts,
        });
    }

    /**
     * Forward-geocode a city/state or postal code to coordinates.
     */
    async geocodeLocation(query) {
        const params = new URLSearchParams({ query });
        return this.fetch(`/geocode?${params}`);
    }

    // ── Planner / Long Rides ─────────────────────────────────

    async getLongRideRecommendations(options = {}) {
        const params = new URLSearchParams();
        if (options.forecastDays) params.append('forecast_days', options.forecastDays);
        if (options.minDistance) params.append('min_distance', options.minDistance);
        if (options.maxDistance) params.append('max_distance', options.maxDistance);
        const qs = params.toString();
        return this.fetch(`/planner/recommendations${qs ? '?' + qs : ''}`);
    }

    async getRidesNearLocation(lat, lon, options = {}) {
        const params = new URLSearchParams({ lat, lon });
        if (options.radiusMiles) params.append('radius_miles', options.radiusMiles);
        if (options.limit) params.append('limit', options.limit);
        return this.fetch(`/planner/rides/nearby?${params}`);
    }

    async getLongRideDetails(rideId) {
        return this.fetch(`/planner/rides/${encodeURIComponent(rideId)}`);
    }

    async analyzeLongRide(distance, duration, date = null) {
        const body = { distance, duration };
        if (date) body.date = date;
        return this.fetch('/planner/analyze', {
            method: 'POST',
            body: JSON.stringify(body),
            // Read-only computation sent as POST: safe to retry (#671).
            maxAttempts: this.retryAttempts,
        });
    }

    // ── Saved Plans ────────────────────────────────────────

    async getPlans() {
        return this.fetch('/plans');
    }

    async savePlan(planData) {
        return this.fetch('/plans', {
            method: 'POST',
            body: JSON.stringify(planData),
        });
    }

    async deletePlan(planId) {
        return this.fetch(`/plans/${planId}`, {
            method: 'DELETE',
        });
    }

    /**
     * Whether the Reports-page ride chat has an Anthropic key configured (#608).
     */
    async getChatStatus() {
        return this.fetch('/chat/status');
    }

    /**
     * Send the running chat transcript; returns {reply, tool_calls}.
     * One attempt only (each call is billed), with a long timeout because a
     * reply can take several tool-call rounds.
     */
    async sendChatMessage(messages) {
        return this.fetch('/chat', {
            method: 'POST',
            body: JSON.stringify({ messages }),
            timeoutMs: 150000,
            maxAttempts: 1,
        });
    }

    async get(endpoint) {
        return this.fetch(endpoint, { method: 'GET' });
    }

    async post(endpoint, body) {
        return this.fetch(endpoint, {
            method: 'POST',
            body: JSON.stringify(body),
        });
    }
}

// Create global API client instance
window.apiClient = new APIClient();

// Export for module usage
if (typeof module !== 'undefined' && module.exports) {
    module.exports = APIClient;
}
