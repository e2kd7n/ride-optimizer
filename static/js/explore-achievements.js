/**
 * Explore: the rider's yard(inho) and übersquadrat(inho) (#637).
 *
 * Both are computed server-side over the full ride history
 * (GET /api/exploration/achievements). Each coverage response carries an
 * `achievements_version`; this module refetches a zoom's achievements only
 * when that changes, rather than every map pan, then hands explore.js the
 * yard tile keys and the übersquadrat squares to draw, and fills the stats
 * line under the coverage legend.
 *
 * It also formats a plotted route's yard / übersquadrat gain for its route
 * card (formatDelta, #640), and the "Grow übersquadrat" / "Grow yard" card
 * badges and preview line (#638, #639).
 *
 * The pure helpers (runsToKeys, squareLatLngBounds, formatStats,
 * formatDelta) are exported for node tests; the rest needs a browser.
 */
(function (root) {
    'use strict';

    const NAMES = {
        14: { yard: 'Yard', uber: 'Übersquadrat' },
        17: { yard: 'Yardinho', uber: 'Übersquadratinho' },
    };
    const STORAGE_KEYS = { yard: 'explore.showYard', uber: 'explore.showUbersquadrat' };

    /** Run-length rows [[y, x0, x1], ...] → Set of "x,y" keys. */
    function runsToKeys(runs) {
        const keys = new Set();
        if (!Array.isArray(runs)) return keys;
        for (const [y, x0, x1] of runs) {
            for (let x = x0; x <= x1; x++) keys.add(`${x},${y}`);
        }
        return keys;
    }

    /** Leaflet [[south, west], [north, east]] of the n×n tile square whose
     *  top-left tile is (x, y) at `zoom`. */
    function squareLatLngBounds(x, y, n, zoom) {
        const z = Math.pow(2, zoom);
        const lon = tx => tx / z * 360 - 180;
        const lat = ty => Math.atan(Math.sinh(Math.PI * (1 - 2 * ty / z))) * 180 / Math.PI;
        return [[lat(y + n), lon(x)], [lat(y), lon(x + n)]];
    }

    /** One stats string for a zoom's achievements, e.g.
     *  "Yard 412 · Übersquadrat 18×18 (+2 other positions)". */
    function formatStats(a) {
        if (!a) return '';
        const names = NAMES[a.zoom] || NAMES[14];
        const yard = (a.yard && a.yard.size) || 0;
        const u = a.ubersquadrat || {};
        const n = u.n || 0;
        let text = `${names.yard} ${yard.toLocaleString()} · ${names.uber} ${n}×${n}`;
        const others = (u.position_count || 0) - 1;
        if (n > 0 && others > 0) {
            text += ` (+${others.toLocaleString()} other position${others === 1 ? '' : 's'})`;
        }
        return text;
    }

    // Short names for a route card's title line (#640), where the review
    // asked for ~20 characters per zoom; the tooltip spells them out.
    const SHORT_NAMES = {
        14: { yard: 'yard', uber: 'über' },
        17: { yard: 'yardinho', uber: 'überinho' },
    };

    /** A plotted route's yard / übersquadrat gain (#640) as card text, from
     *  POST /api/exploration/achievement-delta's `achievementDelta`
     *  ({"14": {yard: {before, after}, ubersquadrat: {before, after}}, ...}).
     *  Only the zooms in `zooms` (the grid toggle) are shown. Returns
     *  {text: "+57 yard · über 18→19", title: "<full sentence>"}, or null
     *  when nothing grows — the card then shows nothing. */
    function formatDelta(delta, zooms, skip = null) {
        if (!delta) return null;
        const texts = [];
        const titles = [];
        for (const zoom of zooms) {
            const d = delta[zoom] || delta[String(zoom)];
            if (!d) continue;
            const short = SHORT_NAMES[zoom] || SHORT_NAMES[14];
            const names = NAMES[zoom] || NAMES[14];
            const y = d.yard || {};
            const u = d.ubersquadrat || {};
            // A grow mode's own badge already shows its achievement (#638,
            // #639), so `skip` ({zoom, kind: 'yard' | 'uber'}) leaves it out.
            const skipped = (kind) => !!skip && skip.zoom === zoom && skip.kind === kind;
            const yardGain = skipped('yard') ? 0 : (y.after || 0) - (y.before || 0);
            const uberGrows = !skipped('uber') && (u.after || 0) > (u.before || 0);
            if (yardGain > 0) {
                texts.push(`+${yardGain.toLocaleString()} ${short.yard}`);
                titles.push(`${names.yard} ${(y.before || 0).toLocaleString()} → ${y.after.toLocaleString()} tiles`);
            }
            if (uberGrows) {
                texts.push(`${short.uber} ${u.before || 0}→${u.after}`);
                titles.push(`${names.uber} ${u.before || 0}×${u.before || 0} → ${u.after}×${u.after}`);
            }
        }
        if (!texts.length) return null;
        return {
            text: texts.join(' · '),
            title: `Riding this road route would grow your ${titles.join('; ')}.`,
        };
    }

    // ── Grow modes (#638, #639) ──────────────────────────────────────

    /** Display names for a zoom: {yard: 'Yard', uber: 'Übersquadrat'}. */
    function names(zoom) {
        return NAMES[zoom] || NAMES[14];
    }

    /** "Grow übersquadrat" route card badge: how much of the target square
     *  a route claims — "Completes 19×19 übersquadrat" or "12 of 23 tiles
     *  toward 19×19". */
    function formatUberProgress(side, covered, total, zoom) {
        if (total > 0 && covered >= total) {
            return `Completes ${side}×${side} ${names(zoom).uber.toLowerCase()}`;
        }
        return `${covered} of ${total} tiles toward ${side}×${side}`;
    }

    /** "Grow yard" route card badge: "Yard 412 → 469 (+57)". */
    function formatYardChange(before, after, zoom) {
        const gain = after - before;
        return `${names(zoom).yard} ${before.toLocaleString()} → ${after.toLocaleString()} (${gain >= 0 ? '+' : ''}${gain.toLocaleString()})`;
    }

    /** The line under Generate for a square candidate:
     *  "19×19 needs 23 tiles · ~14 mi". `distanceText` is pre-formatted. */
    function formatSquareSummary(candidate, distanceText) {
        if (!candidate) return '';
        const n = candidate.missingCount;
        let text = `${candidate.side}×${candidate.side} needs ${n} tile${n === 1 ? '' : 's'}`;
        if (distanceText) text += ` · ~${distanceText}`;
        return text;
    }

    /** Yard gain bucket for the preview shading (#639): 0 none, 1 some
     *  (+1..+2), 2 high (+3 or more). Three steps read better outdoors than
     *  a gradient. */
    function gainBucket(gain) {
        if (!(gain > 0)) return 0;
        return gain >= 3 ? 2 : 1;
    }

    // ── Browser state ────────────────────────────────────────────────

    // zoom -> { version, askedFor, data, yardKeys }. `askedFor` is the
    // version a coverage response named when we fetched: a cached corridor
    // box can name an older one than the server now answers with, and that
    // shouldn't trigger a refetch on every coverage load.
    const state = {};
    const inflight = {};    // zoom -> { version, promise }

    function readToggle(kind) {
        // Shown unless the rider turned it off; no storage means shown.
        try {
            return !root.localStorage || root.localStorage.getItem(STORAGE_KEYS[kind]) !== '0';
        } catch (e) {
            return true;
        }
    }
    const show = { yard: readToggle('yard'), uber: readToggle('uber') };

    function setShow(kind, on) {
        show[kind] = !!on;
        try {
            if (root.localStorage) root.localStorage.setItem(STORAGE_KEYS[kind], on ? '1' : '0');
        } catch (e) { /* private mode: keep it for this page only */ }
    }

    /** Make sure each coverage result's zoom has achievements matching its
     *  `achievements_version`. Resolves true when anything new arrived (the
     *  caller should redraw). Fetch failures leave the last good data in
     *  place and resolve false — the map just keeps drawing without them. */
    function sync(coverageResults, api) {
        const jobs = [];
        for (const c of coverageResults) {
            if (!c || !c.zoom || !c.achievements_version) continue;
            const zoom = c.zoom;
            const version = c.achievements_version;
            const have = state[zoom];
            if (have && (have.version === version || have.askedFor === version)) continue;
            if (inflight[zoom] && inflight[zoom].version === version) {
                jobs.push(inflight[zoom].promise);
                continue;
            }
            const promise = api.getAchievements(zoom).then((data) => {
                if (!data || data.status !== 'success') return false;
                state[zoom] = {
                    version: data.achievements_version,
                    askedFor: version,
                    data,
                    yardKeys: runsToKeys(data.yard && data.yard.runs),
                };
                return true;
            }).catch(() => false).finally(() => {
                if (inflight[zoom] && inflight[zoom].promise === promise) delete inflight[zoom];
            });
            inflight[zoom] = { version, promise };
            jobs.push(promise);
        }
        return Promise.all(jobs).then(results => results.some(Boolean));
    }

    /** Yard tile keys to highlight at `zoom` (empty when hidden/unknown). */
    function yardKeys(zoom) {
        return (show.yard && state[zoom]) ? state[zoom].yardKeys : new Set();
    }

    /** Leaflet bounds of the übersquadrat to outline at `zoom` — the first
     *  tied position only; the stats line counts the others. */
    function ubersquadratBounds(zoom) {
        if (!show.uber || !state[zoom]) return null;
        const u = state[zoom].data.ubersquadrat || {};
        if (!u.n || !u.positions || !u.positions.length) return null;
        const [x, y] = u.positions[0];
        return squareLatLngBounds(x, y, u.n, zoom);
    }

    /** What the drawn map depends on, for explore.js's redraw signature. */
    function signature(zooms) {
        return zooms.map(z => `${z}:${state[z] ? state[z].version : '-'}`).join(',') +
            `|${show.yard ? 1 : 0}${show.uber ? 1 : 0}`;
    }

    /** Fill the stats line for the zooms on screen. */
    function renderStats(el, zooms) {
        if (!el) return;
        const lines = zooms.map(z => state[z] && formatStats(state[z].data)).filter(Boolean);
        el.textContent = lines.join(' / ');
        el.classList.toggle('d-none', lines.length === 0);
    }

    const api = {
        runsToKeys, squareLatLngBounds, formatStats, formatDelta,
        names, formatUberProgress, formatYardChange, formatSquareSummary, gainBucket,
        sync, yardKeys, ubersquadratBounds, signature, renderStats,
        isShown: kind => show[kind], setShow,
    };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.ExploreAchievements = api;
})(typeof self !== 'undefined' ? self : this);
