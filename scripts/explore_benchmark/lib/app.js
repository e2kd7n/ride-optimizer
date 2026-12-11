// Minimal client for the live app's API (through the ssh tunnel): CSRF
// cookie handling, coverage, roadless (water) tiles and ORS routes, with a
// client-side pace so a full run stays under the backend's route limit.
'use strict';

const sleep = (ms) => new Promise(r => setTimeout(r, ms));

/** Sliding-window pacer: at most `limit` calls in any `windowMs`. */
function makePacer(limit, windowMs = 60000, now = () => Date.now(), wait = sleep) {
    const times = [];
    return async function pace() {
        for (;;) {
            const t = now();
            while (times.length && times[0] <= t - windowMs) times.shift();
            if (times.length < limit) { times.push(t); return; }
            await wait(times[0] + windowMs - t + 50);
        }
    };
}

/**
 * base: API base, e.g. http://127.0.0.1:18083/api.
 * routesPerMin: client-side cap on /exploration/route calls (the app allows
 * exploration.rate_limit_route, 40/min on the Pi; stay under it so a run
 * never looks like a worse route because of a 429).
 */
function createAppClient({ base, routesPerMin = 30, rateLimitRetries = 6, rateLimitWaitMs = 15000, log = console.error }) {
    let cookie = '', csrf = null;
    const paceRoute = makePacer(routesPerMin);
    const counters = { routeCalls: 0, routeFailures: 0, rateLimitWaits: 0 };

    async function api(pathname, opts = {}) {
        if (!csrf) {
            const r = await fetch(`${base}/csrf-token`);
            cookie = (r.headers.getSetCookie?.() || []).map(c => c.split(';')[0]).join('; ');
            csrf = (await r.json()).csrf_token;
        }
        const r = await fetch(`${base}${pathname}`, {
            ...opts,
            signal: AbortSignal.timeout(opts.timeoutMs || 120000),
            headers: { 'Content-Type': 'application/json', Cookie: cookie, 'X-CSRFToken': csrf, ...(opts.headers || {}) },
        });
        const body = await r.json().catch(() => ({}));
        if (r.status === 429) {
            body.rateLimited = true;
            if (!body.message) body.message = 'rate limited (429)';
        }
        return body;
    }

    /** Coverage for a [S, W, N, E] box at `zoom`. */
    async function coverage(box, zoom) {
        const [s, w, n, e] = box;
        const cov = await api(`/exploration/tiles?south=${s}&west=${w}&north=${n}&east=${e}&zoom=${zoom}`);
        if (cov.status !== 'success') throw new Error(`coverage failed: ${cov.message || JSON.stringify(cov).slice(0, 200)}`);
        return cov;
    }

    /**
     * Real roadless (open water) runs for a [S, W, N, E] box. Water for a cold
     * area downloads in the background (9ab942a), so a lookup with failed
     * boxes is retried a few times before giving up. Returns
     * { runs, failedBoxes }.
     */
    async function roadless(box, zoom, { attempts = 4, waitMs = 20000 } = {}) {
        const boxes = [box.map(v => v.toFixed(5)).join(',')].join(';');
        let last = null;
        for (let i = 0; i < attempts; i++) {
            if (i) { log(`  water lookup incomplete, retrying in ${waitMs / 1000}s…`); await sleep(waitMs); }
            const res = await api(`/exploration/roadless-tiles?boxes=${encodeURIComponent(boxes)}&zoom=${zoom}`, { timeoutMs: 90000 })
                .catch(e => ({ status: 'error', message: e.message }));
            last = res;
            if (res.status === 'success' && !res.failed_boxes) return { runs: res.roadless_runs || [], failedBoxes: 0 };
        }
        if (last && last.status === 'success') return { runs: last.roadless_runs || [], failedBoxes: last.failed_boxes };
        return { runs: [], failedBoxes: 1, error: (last && last.message) || 'no response' };
    }

    /** The APIClient surface refineRoute uses (getExplorationRoute only). */
    const routeClient = {
        async getExplorationRoute({ waypoints, surfacePreference = 'any', exclude, bounds }) {
            const body = { waypoints, surface_preference: surfacePreference };
            if (exclude) body.exclude = exclude;
            if (bounds) body.bounds = bounds;
            counters.routeCalls++;
            let res;
            // The backend's limit also counts calls from earlier runs (and the
            // rider's own browser), so a 429 waits and retries rather than
            // turning into a worse-looking route.
            for (let attempt = 0; ; attempt++) {
                await paceRoute();
                res = await api('/exploration/route', { method: 'POST', body: JSON.stringify(body) })
                    .catch(e => ({ status: 'error', message: e.message }));
                if (!res.rateLimited || attempt >= rateLimitRetries) break;
                counters.rateLimitWaits++;
                log(`  rate limited, waiting ${rateLimitWaitMs / 1000}s…`);
                await sleep(rateLimitWaitMs);
            }
            // refineRoute keeps its last good route when a later call fails, so
            // a failed call looks like a worse route rather than an error.
            // Count failures so those results get flagged.
            if (!res || res.status !== 'success') {
                counters.routeFailures++;
                log(`  route call ${counters.routeCalls} failed: ${(res && (res.message || res.error)) || 'no response'}`);
            }
            return res;
        },
    };

    return { api, coverage, roadless, routeClient, counters };
}

module.exports = { createAppClient, makePacer };
