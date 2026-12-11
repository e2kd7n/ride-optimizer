// Route metrics for the Explore benchmark. Pure functions: no network, no DOM.
//
// Tile math comes from `tileMath`, the benchmark checkout's own
// static/js/explore-refine.js (passed in, not the code under test), so a
// before/after pair is always measured with the same yardstick. The
// cluster-rule check below is a separate implementation from the app's
// clusterSweepTargets, so a refineRoute bug can't hide its own leftovers.
'use strict';

const N4 = [[1, 0], [-1, 0], [0, 1], [0, -1]];

function hav(a, b) {
    const dLat = (b[0] - a[0]) * Math.PI / 180, dLon = (b[1] - a[1]) * Math.PI / 180;
    const h = Math.sin(dLat / 2) ** 2 +
        Math.cos(a[0] * Math.PI / 180) * Math.cos(b[0] * Math.PI / 180) * Math.sin(dLon / 2) ** 2;
    return 2 * 6371000 * Math.asin(Math.sqrt(h));
}

function bearing(a, b) {
    const y = Math.sin((b[1] - a[1]) * Math.PI / 180) * Math.cos(b[0] * Math.PI / 180);
    const x = Math.cos(a[0] * Math.PI / 180) * Math.sin(b[0] * Math.PI / 180) -
        Math.sin(a[0] * Math.PI / 180) * Math.cos(b[0] * Math.PI / 180) * Math.cos((b[1] - a[1]) * Math.PI / 180);
    return Math.atan2(y, x) * 180 / Math.PI;
}

/** Turns in a road polyline: resample to ~25 m, heading change between 40-50 m
 *  legs either side of each sample. A turn is >= 60 degrees, a U-turn >= 150;
 *  turns closer than three samples count once. */
function turnStats(coords) {
    if (!coords || coords.length < 2) return { turns: 0, uturns: 0 };
    const pts = [coords[0]];
    let acc = 0;
    for (let i = 1; i < coords.length; i++) {
        acc += hav(coords[i - 1], coords[i]);
        if (acc >= 25) { pts.push(coords[i]); acc = 0; }
    }
    pts.push(coords[coords.length - 1]);
    let turns = 0, uturns = 0, lastTurnIdx = -10;
    for (let i = 2; i < pts.length - 2; i++) {
        const h1 = bearing(pts[i - 2], pts[i]), h2 = bearing(pts[i], pts[i + 2]);
        let d = Math.abs(h2 - h1);
        if (d > 180) d = 360 - d;
        if (d >= 60 && i - lastTurnIdx > 2) {
            turns++;
            if (d >= 150) uturns++;
            lastTurnIdx = i;
        }
    }
    return { turns, uturns };
}

/** Is `[lat, lon]` inside `[S, W, N, E]`? */
function inBox(p, box) {
    return p[0] >= box[0] && p[0] <= box[2] && p[1] >= box[1] && p[1] <= box[3];
}

/**
 * Independent cluster-rule check: unclaimed tiles edge-adjacent to a tile the
 * route crosses that are themselves part of a cluster (have an unclaimed
 * edge-neighbour) — i.e. tiles the route should have swept. Tiles that are
 * visited, roadless (water) or whose centre is outside `horizon` don't count.
 * Unreachable-by-road tiles can't be told apart here, so the count is an
 * upper bound on real rule violations; compare it against stats.sweepUnreachable.
 *
 * grid: { zoom, visited: Set<"x,y">, isRoadless(x, y) }; horizon: [S, W, N, E].
 * Returns the sorted list of "x,y" keys.
 */
function clusterTilesLeft(coords, grid, horizon, tileMath) {
    const zoom = grid.zoom;
    const crossed = tileMath.tilesTouched(coords, zoom);
    const unclaimed = (x, y) => {
        if (grid.visited.has(`${x},${y}`) || grid.isRoadless(x, y)) return false;
        if (!horizon) return true;
        const tb = tileMath.tileBounds(x, y, zoom);
        return inBox([(tb[0] + tb[2]) / 2, (tb[1] + tb[3]) / 2], horizon);
    };
    const left = new Set();
    for (const k of crossed) {
        const [cx, cy] = k.split(',').map(Number);
        for (const [dx, dy] of N4) {
            const x = cx + dx, y = cy + dy;
            if (crossed.has(`${x},${y}`) || !unclaimed(x, y)) continue;
            if (N4.some(([ax, ay]) => unclaimed(x + ax, y + ay))) left.add(`${x},${y}`);
        }
    }
    return [...left].sort();
}

/** Outermost spurs (out-and-back stubs / lollipops) and the "wasted" ones,
 *  which claim no tile the rest of the route doesn't. */
function spurSummary(spurs) {
    const outer = spurs.filter(s => !spurs.some(o => o !== s && o.fromKm <= s.fromKm && o.toKm >= s.toKm &&
        (o.toKm - o.fromKm) > (s.toKm - s.fromKm)));
    const wasted = outer.filter(s => s.exclusiveTiles === 0);
    return {
        outer,
        spurs: outer.length,
        wastedSpurs: wasted.length,
        wastedKm: wasted.reduce((t, s) => t + s.toKm - s.fromKm, 0),
    };
}

/**
 * Every metric the table reports, for one planned route.
 * plan: { coords, km, walkM?, ms, calls, failures, stats? }
 */
function measure(plan, grid, horizon, tileMath) {
    const { coords } = plan;
    const g = [{ zoom: grid.zoom, visited: grid.visited, isRoadless: grid.isRoadless }];
    const newTiles = tileMath.countNewTiles(coords, g);
    const km = plan.km;
    const { turns, uturns } = turnStats(coords);
    const sp = spurSummary(tileMath.findSpurs(coords, null, g));
    const left = clusterTilesLeft(coords, grid, horizon, tileMath);
    return {
        km, newTiles, tilesPerKm: km > 0 ? newTiles / km : 0,
        turns, uturns, turnsPerKm: km > 0 ? turns / km : 0,
        spurs: sp.spurs, wastedSpurs: sp.wastedSpurs, wastedKm: sp.wastedKm,
        clusterTilesLeft: left.length,
        unreachable: plan.stats && typeof plan.stats.sweepUnreachable === 'number' ? plan.stats.sweepUnreachable : null,
        // The sweep stopped at its distance cap (1.25x target): leftovers past it are allowed by the rule.
        sweepCapped: plan.stats ? !!(plan.stats.sweepOverBudget || plan.stats.sweepCapped) : null,
        // refineRoute ran out of its per-plot router-call budget (#675).
        callBudgetHit: plan.stats ? !!plan.stats.budgetLimited : null,
        walkM: typeof plan.walkM === 'number' ? plan.walkM : null,
        calls: plan.calls, failures: plan.failures || 0,
        seconds: plan.ms / 1000,
    };
}

module.exports = { hav, bearing, turnStats, inBox, clusterTilesLeft, spurSummary, measure };
