/**
 * exploration-worker.js — Browser-side route optimization Web Worker
 *
 * Runs clustering + TSP off the main thread so the UI stays responsive.
 * Generates one route per compass quadrant (NE/SE/SW/NW) that has reachable
 * unvisited tiles, streaming each as it finishes rather than waiting for all.
 *
 * Input message: {start, end?, distanceKm, mode, routeType, shape, coverageData, coverageDataSecondary?, optimizeFor}
 *   - start: {lat, lon}
 *   - end: {lat, lon} | null (null = round-trip back to start)
 *   - distanceKm: target route distance
 *   - mode: 'tiles' | 'roads'
 *   - routeType: 'round_trip' | 'point_to_point'
 *   - shape: 'loop' | 'out_and_back' | 'point_to_point' (#489) — for a
 *       round trip, whether outbound/return should be biased toward
 *       different corridors (loop) or deliberately retrace the same one
 *       (out_and_back). Ignored when routeType is 'point_to_point'.
 *   - coverageData: {visited: {"x,y": {...}}, total_in_bounds, bounds, zoom,
 *       roadless_runs?: [[y, x0, x1]]} — roadless_runs (#525, #604) lists
 *       row runs of tiles (x0..x1 inclusive) that fall inside open water
 *       (OSM natural=water polygons and coastline-bounded water), i.e. not
 *       bikeable or walkable; excluded from new-tile targeting.
 *       Absent/empty when the roadless lookup wasn't available.
 *   - coverageDataSecondary: same shape as coverageData, at a different zoom | null
 *       When present ("Both" grid mode), routes are optimized against both
 *       grids at once — each grid's zones are found independently (tile
 *       adjacency only makes sense within a single zoom's coordinate space),
 *       then the best zones from each are merged into one route per quadrant.
 *   - optimizeFor: 'tiles' | 'efficiency' | 'frontier' | 'infill' |
 *       'grow_yard' | 'grow_ubersquadrat'
 *       'frontier' favors zones bordering mostly unexplored territory,
 *       pushing coverage outward; 'infill' favors zones tucked inside
 *       already-ridden coverage, closing gaps near home first. Both are
 *       generic heuristics that don't know the rider's actual yard (#639
 *       kept them, with clearer help text); the two grow modes need
 *       `objective`.
 *   - objective: (#638, #639) the achievement a grow mode targets, scored by
 *       the planner-agnostic functions in explore-objectives.js:
 *       {kind: 'ubersquadrat', zoom, side, x, y, missing: [[x, y]]} — one
 *       next-size square (top-left x, y); its missing tiles are a mandatory
 *       target set, routed whole when the distance allows, otherwise as
 *       many as fit;
 *       {kind: 'yard', zoom, components} — `components` is the
 *       /api/exploration/yard-components response for the coverage area;
 *       targets are scored by marginal yard gain per km, bridges to other
 *       clusters included, re-scored after every pick.
 *   - areaBounds: [south, west, north, east] | [[lat, lon], ...] | null
 *       (#491) — rider-drawn target area, a box or a polygon. When present,
 *       further restricts reachable tiles to those inside it, in addition to
 *       (not instead of) the reach radius derived from distanceKm.
 *   - unitSystem: 'metric' | 'imperial' (#672) — units for the wind label
 *   - windDirectionDeg/windSpeedKph: number | null (#453) — current wind, if
 *       available. Used only as a tie-break between otherwise-equal-yield
 *       tour orientations (headwind out, tailwind back) for round trips with
 *       ≥2 zones; ignored for point-to-point routes or when unavailable.
 *   - ptpEfficientKm/ptpWild: number|null / boolean (#540) — for
 *       point-to-point only. ptpEfficientKm is the routed origin->destination
 *       distance from a one-off ORS call the caller made before generation;
 *       ptpWild is false when the requested distanceKm is close enough to it
 *       that Phase 1 shouldn't over-search for candidates Phase 2 will
 *       discard anyway. Both ignored for round trips.
 *   - isPtpCorridor: boolean — true when a far-apart point-to-point pair put
 *       coverageData in corridor mode (a narrow bbox around the direct
 *       start->end line). Restricts Phase 1 to the single quadrant facing
 *       `end` instead of all 4, since a corridor bbox essentially never has
 *       real candidates outside that direction. Ignored for round trips and
 *       for close-together point-to-point pairs (viewport-bounds coverage),
 *       where other quadrants can hold genuinely distinct route options.
 *
 * Output messages (streamed):
 *   {type: 'route', route: {direction, waypoints, windLabel, stats, objective?}}  — one per generated route
 *       objective (grow modes): {kind: 'ubersquadrat', zoom, side, x, y,
 *       missing, planned, total, complete} or {kind: 'yard', zoom, before,
 *       after, bridges}; waypoints of a mandatory set carry mandatory: true
 *   {type: 'done', totalRoutes, stats}                     — sent once, after all routes
 *   {type: 'error', message}                                — fatal error
 */

// Yard / übersquadrat objective functions (#638, #639), shared with the page
// and the future own-router planner. Node tests put it on `self` instead.
if (typeof self !== 'undefined' && !self.ExploreObjectives && typeof importScripts === 'function') {
    importScripts('/js/explore-objectives.js?v=1');
}

// Echoed on every message so the page can drop results from a run it has
// since abandoned (a regenerate while this run was still queued/streaming).
let _currentRunId = null;

function post(msg) {
    self.postMessage(_currentRunId == null ? msg : { ...msg, runId: _currentRunId });
}

self.onmessage = function (e) {
    _currentRunId = (e.data && e.data.runId != null) ? e.data.runId : null;
    try {
        const summary = optimize(e.data);
        post({ type: 'done', ...summary });
    } catch (err) {
        post({ type: 'error', message: err.message });
    }
};

function reportProgress(message) {
    post({ type: 'progress', message });
}

const QUADRANTS = ['NE', 'SE', 'SW', 'NW'];
const GRID_LABELS = { 14: 'squadrats', 17: 'squadratinhos' };

/**
 * Scan one coverage grid and bucket its reachable unvisited tiles by
 * compass quadrant from the start point. Bucketing individual tiles (not
 * zones) before flood-filling means one large contiguous unexplored area
 * still splits into a distinct route per direction rather than collapsing
 * into a single zone/route.
 */
/** Is (lat, lon) inside a drawn area — a [south, west, north, east] box or
 *  a [[lat, lon], ...] polygon (ray casting)? */
function pointInArea(lat, lon, area) {
    if (!Array.isArray(area[0])) {
        const [south, west, north, east] = area;
        return lat >= south && lat <= north && lon >= west && lon <= east;
    }
    let inside = false;
    for (let i = 0, j = area.length - 1; i < area.length; j = i++) {
        const [yi, xi] = area[i];
        const [yj, xj] = area[j];
        if ((yi > lat) !== (yj > lat) && lon < xi + (lat - yi) * (xj - xi) / (yj - yi)) {
            inside = !inside;
        }
    }
    return inside;
}

/**
 * Wind speed in the rider's unit. The worker can't see common.js or
 * localStorage, so explore.js passes `unitSystem` in with the job (#672);
 * anything but 'metric' reads as imperial, the app-wide default.
 */
function formatWindSpeed(kph, unitSystem) {
    return unitSystem === 'metric'
        ? `${Math.round(kph)} km/h`
        : `${Math.round(kph * 0.621371)} mph`;
}

/** Shortest distance in km from (lat, lon) to a [[lat, lon], ...] polyline,
 *  using a local equirectangular projection (fine at corridor scale). */
function distanceToPolylineKm(lat, lon, coords) {
    const kmPerDegLat = 111.32;
    const kmPerDegLon = 111.32 * Math.cos(lat * Math.PI / 180);
    let best = Infinity;
    for (let i = 0; i < coords.length; i++) {
        const ax = (coords[i][1] - lon) * kmPerDegLon;
        const ay = (coords[i][0] - lat) * kmPerDegLat;
        if (i === coords.length - 1) {
            best = Math.min(best, Math.hypot(ax, ay));
            break;
        }
        const bx = (coords[i + 1][1] - lon) * kmPerDegLon;
        const by = (coords[i + 1][0] - lat) * kmPerDegLat;
        const dx = bx - ax;
        const dy = by - ay;
        const len2 = dx * dx + dy * dy;
        const t = len2 > 0 ? Math.max(0, Math.min(1, -(ax * dx + ay * dy) / len2)) : 0;
        best = Math.min(best, Math.hypot(ax + t * dx, ay + t * dy));
    }
    return best;
}

function scanGrid(coverageData, start, reachRadius, areaBounds, corridorConstraint) {
    const bounds = coverageData.bounds;
    if (!bounds) throw new Error('Coverage data has no bounds');
    const zoom = coverageData.zoom || 14;

    const visitedSet = new Set(Object.keys(coverageData.visited || {}));
    // #525: exclude tiles that are open water (not bikeable or walkable)
    // from "new tile" targeting. Best-effort: empty/absent when the
    // roadless lookup failed.
    const isRoadless = buildRoadlessLookup(coverageData.roadless_runs);
    // Fused build+filter: a corridor bbox for a far-apart point-to-point
    // route can span many tiles, most of them already ridden — skip
    // allocating a tile object at all for anything visited/roadless instead
    // of building the full grid and filtering it a moment later.
    const unvisited = buildUnvisitedTileSet(bounds, zoom, visitedSet, isRoadless);

    let reachableTiles = unvisited.filter(
        t => haversineKm(start.lat, start.lon, t.lat, t.lon) <= reachRadius
    );
    // #491: rider-drawn target area, additional to (not instead of) the
    // reach radius — a drawn box narrows which reachable tiles count,
    // it doesn't override how far the route is allowed to travel.
    if (areaBounds) {
        reachableTiles = reachableTiles.filter(t => pointInArea(t.lat, t.lon, areaBounds));
    }
    // #405 workout combo: only tiles within maxDetourKm of the workout's
    // route count, so the result stays a detour off that ride. This was
    // accepted but silently ignored, making the combo a plain loop.
    if (corridorConstraint && Array.isArray(corridorConstraint.coordinates)
            && corridorConstraint.coordinates.length > 0) {
        const maxKm = corridorConstraint.maxDetourKm || 1.5;
        reachableTiles = reachableTiles.filter(
            t => distanceToPolylineKm(t.lat, t.lon, corridorConstraint.coordinates) <= maxKm
        );
    }

    const buckets = { NE: [], SE: [], SW: [], NW: [] };
    for (const t of reachableTiles) {
        buckets[quadrantFor(bearingDeg(start.lat, start.lon, t.lat, t.lon))].push(t);
    }

    // Loaded coverage area in tile coordinates (the grow modes stay inside
    // it, since tile status outside is unknown).
    const nw = latLonToTileXY(bounds[2], bounds[1], zoom);
    const se = latLonToTileXY(bounds[0], bounds[3], zoom);
    const tileRange = { minX: nw.x, maxX: se.x, minY: nw.y, maxY: se.y };

    return { zoom, unvisited, reachableTiles, buckets, visitedSet, isRoadless, tileRange };
}

function optimize({ start, end, distanceKm, mode, routeType, shape, coverageData, coverageDataSecondary, optimizeFor, corridorConstraint, areaBounds, windDirectionDeg, windSpeedKph, unitSystem, ptpEfficientKm, ptpWild, isPtpCorridor, objective }) {
    const isRoundTrip = routeType === 'round_trip' || !end;
    // Default to 'loop' for round trips when the caller doesn't specify —
    // matches the pre-#489 behaviour of drawing from whichever quadrant the
    // road network happens to support.
    const effectiveShape = !isRoundTrip ? 'point_to_point' : (shape === 'out_and_back' ? 'out_and_back' : 'loop');
    // #540 — a not-wild point-to-point request only needs candidates near
    // the efficient (routed) origin->destination distance, not the full
    // (possibly much larger) requested distance — Phase 2 won't expand to
    // use anything further out anyway.
    const reachBasisKm = (!isRoundTrip && ptpWild === false && ptpEfficientKm != null) ? ptpEfficientKm : distanceKm;
    const reachRadius = reachBasisKm / (isRoundTrip ? 4 : 3);

    // #638: a chosen square's missing tiles are the whole target set, in
    // place of the free-form zone pool, and make one route.
    if (objective && objective.kind === 'ubersquadrat') {
        const coverage = [coverageData, coverageDataSecondary].find(c => c && (c.zoom || 14) === objective.zoom);
        if (!coverage) throw new Error('Coverage for the target grid is not loaded');
        return optimizeUbersquadrat({ start, end, distanceKm, effectiveShape, coverage, objective });
    }

    reportProgress('Scanning tile grid…');
    const primary = scanGrid(coverageData, start, reachRadius, areaBounds, corridorConstraint);
    const secondary = coverageDataSecondary ? scanGrid(coverageDataSecondary, start, reachRadius, areaBounds, corridorConstraint) : null;
    const grids = secondary ? [primary, secondary] : [primary];

    const totalUnvisited = grids.reduce((sum, g) => sum + g.unvisited.length, 0);
    if (totalUnvisited === 0) {
        return { totalRoutes: 0, stats: { unvisited: 0, zones: 0 } };
    }

    const totalReachable = grids.reduce((sum, g) => sum + g.reachableTiles.length, 0);
    if (totalReachable === 0) {
        const zoneCount = grids.reduce((sum, g) => sum + floodFillZones(g.unvisited).length, 0);
        return {
            totalRoutes: 0,
            stats: { unvisited: totalUnvisited, zones: zoneCount, reachable: 0 },
        };
    }

    // Per grid, candidate zone pool per quadrant. This used to be 8–12,
    // which in densely-ridden areas meant the insertion tour only ever saw a
    // dozen pockets (in 'infill' mode, the dozen most *enclosed* ones) and
    // rode straight past unclaimed tiles a block off its path that were
    // never candidates at all. The insertion scoring already weighs each
    // pocket's tiles against the detour it costs, so give it the whole
    // neighbourhood and let it pick; the cap only bounds worker CPU.
    const perGridCap = secondary ? MAX_POOL_PER_GRID_BOTH : MAX_POOL_PER_GRID;
    // Seeds each quadrant's running claimed-tiles set (#451) with the real
    // ride history, keyed by zoom since tile coordinate spaces differ per grid.
    const visitedSetsByZoom = new Map(grids.map(g => [g.zoom, g.visitedSet]));

    // Corridor mode (far-apart point-to-point pins) bounds the coverage grid
    // to a narrow rectangle around the direct start->end line, so quadrants
    // other than the one facing `end` essentially never have real candidates
    // in them — restricting to that quadrant skips wasted per-quadrant
    // constructInsertionTour work. A close-together point-to-point pair uses
    // the full map viewport as its bounds instead, where other quadrants can
    // hold genuinely distinct candidate clusters (real route-choice
    // diversity, not just wasted compute), so this only narrows the corridor
    // case, not point-to-point generally.
    const relevantQuadrants = (!isRoundTrip && isPtpCorridor)
        ? [quadrantFor(bearingDeg(start.lat, start.lon, end.lat, end.lon))]
        : QUADRANTS;

    // #639: score the objective grid's reachable tiles by yard gain once;
    // each quadrant then picks from its share.
    let yardPlan = null;
    if (objective && objective.kind === 'yard') {
        reportProgress('Scoring yard growth…');
        yardPlan = prepareYardPlan(objective, grids);
    }

    let totalRoutes = 0;
    relevantQuadrants.forEach((dir, i) => {
        reportProgress(`Optimizing ${dir} route (${i + 1}/${relevantQuadrants.length})…`);

        // #489: 'loop' pulls zones from this quadrant AND its clockwise
        // neighbour so outbound/return legs are biased toward different
        // corridors instead of both living in one compass slice.
        // 'out_and_back' deliberately keeps a single quadrant and takes only
        // its single best zone, accepting the retrace rather than fighting
        // the road network for a loop that may not exist there.
        const scanDirs = effectiveShape === 'loop' ? [dir, nextQuadrant(dir)] : [dir];
        const zoneCap = effectiveShape === 'out_and_back' ? 1 : perGridCap;

        // A 'loop' pulls the neighbour quadrant's tiles in alongside this
        // quadrant's own, so a quadrant with zero reachable tiles of its own
        // (e.g. it's entirely open water) would otherwise still produce a
        // route built entirely out of the neighbour's tiles — but labelled
        // with this quadrant's compass direction. Skip it instead.
        if (effectiveShape === 'loop' && grids.every(g => g.buckets[dir].length === 0)) return;

        let pool, selected, objectiveInfo = null;
        if (yardPlan) {
            ({ pool, selected, objectiveInfo } = planYardTour(yardPlan, start, end, distanceKm, scanDirs));
            if (pool.length === 0) return;
        } else {
            pool = grids.flatMap(g => {
                const bucketTiles = scanDirs.flatMap(d => g.buckets[d]);
                const dirZones = floodFillZones(bucketTiles).map(z => ({
                    ...z,
                    distanceFromStart: haversineKm(start.lat, start.lon, z.centroid.lat, z.centroid.lon),
                }));
                const scored = scoreZones(dirZones, optimizeFor, g.visitedSet);
                const penalised = applyOverlapPenalty(scored, start, g.visitedSet, g.zoom);
                return penalised.slice(0, zoneCap).map(z => ({
                    ...z,
                    zoom: g.zoom,
                    point: bestCornerPoint(z.tiles, g.zoom, start.lat, start.lon),
                }));
            });
            if (pool.length === 0) return;
            selected = constructInsertionTour(start, end, pool, distanceKm, optimizeFor, visitedSetsByZoom);
        }
        // Nothing in this direction was worth the ride — don't post an empty
        // tour: Phase 2 would route start→start and show a 0.0 mi "route".
        // (A point-to-point trip still has somewhere to go, so it's kept.)
        if (selected.length === 0 && isRoundTrip) return;

        // #453: once outbound/return phases exist (≥2 zones, round trip),
        // prefer whichever traversal direction faces the wind on the way out
        // and rides it on the way back. Reversing the visit order doesn't
        // change which zones/tiles are claimed — only which end of the tour
        // is "outbound" — so this is a pure tie-break, never a factor in
        // which zones got selected above.
        let windLabel = null;
        if (isRoundTrip && selected.length > 1 && windDirectionDeg != null && windSpeedKph != null) {
            const forwardBearing = bearingDeg(start.lat, start.lon, selected[0].point.lat, selected[0].point.lon);
            const reverseBearing = bearingDeg(start.lat, start.lon, selected[selected.length - 1].point.lat, selected[selected.length - 1].point.lon);
            const forwardHeadwind = headwindComponent(windSpeedKph, windDirectionDeg, forwardBearing);
            const reverseHeadwind = headwindComponent(windSpeedKph, windDirectionDeg, reverseBearing);
            if (reverseHeadwind > forwardHeadwind) selected.reverse();
            const chosenHeadwind = Math.max(forwardHeadwind, reverseHeadwind);
            if (chosenHeadwind > 0) {
                windLabel = `↰ headwind out, tailwind back · ${formatWindSpeed(windSpeedKph, unitSystem)}`;
            }
        }
        // `tiles` rides along so Phase 2 (explore.js) knows what each
        // waypoint is worth when it has to drop one to fit the distance cap.
        const ordered = selected.map(z => ({ lat: z.point.lat, lon: z.point.lon, tiles: z.tiles.length }));

        const byZoom = new Map();
        for (const z of selected) {
            if (!byZoom.has(z.zoom)) byZoom.set(z.zoom, []);
            byZoom.get(z.zoom).push(z);
        }
        const breakdown = [...byZoom.entries()].map(([zoom, zones]) => ({
            zoom,
            label: GRID_LABELS[zoom] || `zoom ${zoom}`,
            count: zones.reduce((sum, z) => sum + z.tiles.length, 0),
        }));

        // Collect per-zoom new tile lists for map highlighting.
        const newTilesByZoom = [...byZoom.entries()].map(([zoom, zones]) => ({
            zoom,
            tiles: zones.flatMap(z => z.tiles.map(t => ({ x: t.x, y: t.y }))),
        }));

        // Leftover pool zones that Phase 1 didn't select (budget-capped or
        // below the tiles/km bar) — passed through so Phase 2 (explore.js
        // refineRoute) can pull one in if the plotted road route comes back
        // short of the distance target, instead of only being able to pad
        // with a straight-line displacement that may not follow any road.
        const leftoverCandidates = pool
            .filter(z => !selected.includes(z))
            .map(z => ({ lat: z.point.lat, lon: z.point.lon, tiles: z.tiles.length }));

        totalRoutes++;
        post({
            type: 'route',
            route: {
                direction: dir,
                shape: effectiveShape,
                waypoints: ordered,
                windLabel,
                newTilesByZoom,
                ...(objectiveInfo ? { objective: objectiveInfo } : {}),
                stats: {
                    waypoints: ordered.length,
                    zones: selected.length,
                    unvisited: breakdown.reduce((sum, b) => sum + b.count, 0),
                    breakdown: secondary ? breakdown : null,
                    // Straight-line tour length scaled to a road-distance
                    // estimate, so the preview badge doesn't promise a ride
                    // shorter than the plotted road route will be.
                    distanceKm: routeDistance(start, ordered, end) * ROAD_DETOUR_FACTOR,
                },
            },
            candidates: leftoverCandidates,
        });
    });

    const totalReachableZones = grids.reduce((sum, g) => sum + floodFillZones(g.reachableTiles).length, 0);
    return {
        totalRoutes,
        stats: { unvisited: totalUnvisited, zones: totalReachableZones, reachable: totalReachableZones },
    };
}

// Weight applied when penalising routes that overlap already-visited tiles (#410).
// 0 disables the penalty entirely; raise to 1.0+ to strongly avoid overlap.
const OVERLAP_PENALTY_WEIGHT = 0.5;

function latLonToTileXY(lat, lon, zoom) {
    const n = Math.pow(2, zoom);
    const x = Math.floor((lon + 180) / 360 * n);
    const y = Math.floor((1 - Math.asinh(Math.tan(lat * Math.PI / 180)) / Math.PI) / 2 * n);
    return { x, y };
}

/**
 * Sample the tile keys a straight-line corridor between two points crosses,
 * at ~1 sample per 250m. Shared by the historical overlap estimate below and
 * by the in-progress-tour overlap tracking in constructInsertionTour (#451).
 */
function sampleCorridorTileKeys(latA, lonA, latB, lonB, zoom) {
    const distKm = haversineKm(latA, lonA, latB, lonB);
    const steps = Math.max(2, Math.round(distKm * 4));
    const keys = [];
    for (let i = 1; i < steps; i++) {
        const t = i / steps;
        const { x, y } = latLonToTileXY(latA + (latB - latA) * t, lonA + (lonB - lonA) * t, zoom);
        keys.push(`${x},${y}`);
    }
    return keys;
}

function countKeysInSet(keys, set) {
    let count = 0;
    for (const k of keys) if (set.has(k)) count++;
    return count;
}

/**
 * Estimate how many visited tiles lie along the straight-line corridor from
 * `start` to the zone centroid by sampling the tile grid at intervals.
 * Uses only the already-loaded visitedSet — no extra API calls.
 */
function estimateCorridorOverlap(zone, start, visitedSet, zoom) {
    return countKeysInSet(
        sampleCorridorTileKeys(start.lat, start.lon, zone.centroid.lat, zone.centroid.lon, zoom),
        visitedSet
    );
}

/**
 * Order zones by the user's chosen priority before capping to the top few
 * per direction:
 *   - 'tiles'      : biggest contiguous unexplored areas first (default)
 *   - 'efficiency' : most new tiles per km of travel to reach them
 *   - 'frontier'   : zones bordering mostly unexplored territory first —
 *                    pushes the edge of ridden coverage outward rather than
 *                    circling back into already-explored ground
 *   - 'infill'     : zones tucked inside already-ridden coverage first —
 *                    closes small unclaimed pockets near home before
 *                    reaching for new frontier
 * `visitedSet` (this grid's ridden-tile lookup) is only needed for
 * 'frontier'/'infill', which score zones by how much of their border
 * touches already-visited tiles.
 * After primary sort, a secondary overlap penalty (#410) nudges tied zones
 * toward paths that re-cover fewer visited tiles.
 */
function scoreZones(zones, optimizeFor, visitedSet) {
    const scored = [...zones];
    if (optimizeFor === 'efficiency') {
        scored.sort((a, b) =>
            (b.tiles.length / Math.max(b.distanceFromStart, 0.1)) -
            (a.tiles.length / Math.max(a.distanceFromStart, 0.1))
        );
    } else if (optimizeFor === 'frontier') {
        scored.sort((a, b) => {
            const diff = visitedBorderRatio(a, visitedSet) - visitedBorderRatio(b, visitedSet);
            return diff !== 0 ? diff : b.tiles.length - a.tiles.length;
        });
    } else if (optimizeFor === 'infill') {
        scored.sort((a, b) => {
            const diff = visitedBorderRatio(b, visitedSet) - visitedBorderRatio(a, visitedSet);
            return diff !== 0 ? diff : a.distanceFromStart - b.distanceFromStart;
        });
    } else {
        // Zones are capped at a few tiles, so many tie on size — break ties
        // by distance rather than flood-fill (grid scan) order, which would
        // bias the capped pool toward one edge of the map.
        scored.sort((a, b) => (b.tiles.length - a.tiles.length) || (a.distanceFromStart - b.distanceFromStart));
    }
    return scored;
}

/**
 * Fraction of a zone's border (edges touching tiles outside the zone) that
 * touches already-visited tiles, vs. unvisited/unknown ground. High ratio =
 * the zone is a pocket enclosed by ridden coverage (infill candidate); low
 * ratio = the zone opens mostly onto unexplored ground (frontier candidate).
 */
function visitedBorderRatio(zone, visitedSet) {
    if (!visitedSet) return 0;
    const tileSet = new Set(zone.tiles.map(t => t.key));
    let borderTiles = 0;
    let visitedBorderTiles = 0;
    for (const t of zone.tiles) {
        for (const [dx, dy] of [[0, 1], [0, -1], [1, 0], [-1, 0]]) {
            const nk = `${t.x + dx},${t.y + dy}`;
            if (tileSet.has(nk)) continue;
            borderTiles++;
            if (visitedSet.has(nk)) visitedBorderTiles++;
        }
    }
    return borderTiles === 0 ? 0 : visitedBorderTiles / borderTiles;
}

/**
 * Apply overlap-avoidance as a secondary sort across any mode (#410).
 * `start` and `visitedSet`/`zoom` come from the calling scanGrid context.
 */
function applyOverlapPenalty(zones, start, visitedSet, zoom) {
    if (OVERLAP_PENALTY_WEIGHT === 0 || zones.length <= 1) return zones;
    return zones.map(z => ({
        ...z,
        _overlapScore: z.tiles.length - OVERLAP_PENALTY_WEIGHT * estimateCorridorOverlap(z, start, visitedSet, zoom),
    })).sort((a, b) => b._overlapScore - a._overlapScore);
}

function bearingDeg(lat1, lon1, lat2, lon2) {
    const phi1 = lat1 * Math.PI / 180, phi2 = lat2 * Math.PI / 180;
    const dLambda = (lon2 - lon1) * Math.PI / 180;
    const y = Math.sin(dLambda) * Math.cos(phi2);
    const x = Math.cos(phi1) * Math.sin(phi2) - Math.sin(phi1) * Math.cos(phi2) * Math.cos(dLambda);
    return (Math.atan2(y, x) * 180 / Math.PI + 360) % 360;
}

/**
 * Headwind component (positive) / tailwind (negative) of `windSpeed` for a
 * bearing of `travelBearing`, given wind blowing FROM `windDirection` (#453).
 * Mirrors WindImpactCalculator.calculate_wind_component (src/weather_fetcher.py)
 * so client and server agree on what counts as a headwind.
 */
function headwindComponent(windSpeed, windDirection, travelBearing) {
    let relative = (windDirection - travelBearing) % 360;
    if (relative > 180) relative -= 360;
    if (relative < -180) relative += 360;
    return windSpeed * Math.cos(relative * Math.PI / 180);
}

function quadrantFor(bearing) {
    if (bearing < 90) return 'NE';
    if (bearing < 180) return 'SE';
    if (bearing < 270) return 'SW';
    return 'NW';
}

/** Clockwise-adjacent quadrant, used to pull a loop's return leg from a
 *  different corridor than its outbound leg (#489). */
function nextQuadrant(dir) {
    const i = QUADRANTS.indexOf(dir);
    return QUADRANTS[(i + 1) % QUADRANTS.length];
}

// ── Tile utilities ──────────────────────────────────────────────

/** (x, y) -> whether the tile is open water, from [y, x0, x1] row runs.
 *  Looked up per row rather than expanded into a per-tile Set — an open
 *  lake at zoom 17 is hundreds of thousands of tiles but only a few
 *  hundred runs (#604). Runs may overlap (merged from several requests). */
function buildRoadlessLookup(runs) {
    if (!runs || runs.length === 0) return () => false;
    const byRow = new Map();
    for (const [y, x0, x1] of runs) {
        let row = byRow.get(y);
        if (!row) { row = []; byRow.set(y, row); }
        row.push(x0, x1);
    }
    return (x, y) => {
        const row = byRow.get(y);
        if (!row) return false;
        for (let i = 0; i < row.length; i += 2) {
            if (x >= row[i] && x <= row[i + 1]) return true;
        }
        return false;
    };
}

/** All tiles in `bounds` that aren't already visited or roadless — see the
 *  fused build+filter note at its call site in scanGrid(). */
function buildUnvisitedTileSet(bounds, zoom, visitedSet, isRoadless) {
    const [south, west, north, east] = bounds;
    const n = Math.pow(2, zoom);
    const minX = Math.floor((west + 180) / 360 * n);
    const maxX = Math.floor((east + 180) / 360 * n);
    const minY = Math.floor((1 - Math.asinh(Math.tan(north * Math.PI / 180)) / Math.PI) / 2 * n);
    const maxY = Math.floor((1 - Math.asinh(Math.tan(south * Math.PI / 180)) / Math.PI) / 2 * n);

    const tiles = [];
    for (let x = minX; x <= maxX; x++) {
        for (let y = minY; y <= maxY; y++) {
            const key = `${x},${y}`;
            if (visitedSet.has(key) || isRoadless(x, y)) continue;
            const lat = tileCenterLat(y, zoom);
            const lon = tileCenterLon(x, zoom);
            tiles.push({ key, x, y, lat, lon });
        }
    }
    return tiles;
}

function tileCenterLat(y, zoom) {
    const n = Math.pow(2, zoom);
    const latRad = Math.atan(Math.sinh(Math.PI * (1 - 2 * (y + 0.5) / n)));
    return latRad * 180 / Math.PI;
}

function tileCenterLon(x, zoom) {
    const n = Math.pow(2, zoom);
    return (x + 0.5) / n * 360 - 180;
}

const INSET_M = 5;

/**
 * For a zone (array of tiles), find the single best corner waypoint that
 * maximises the number of unvisited zone tiles claimed in one pass.
 *
 * A tile corner is a grid intersection shared by up to 4 tiles:
 *   tile (x,y) NE corner == (x+1,y) NW == (x,y-1) SE == (x+1,y-1) SW
 *
 * We enumerate every corner of every tile in the zone, count how many
 * zone tiles share it, then pick the highest-scoring corner that is on
 * the approach side (closest to fromLat/fromLon).  The returned point is
 * inset ~5 m diagonally toward the zone centre so the GPS uncertainty
 * doesn't lose the tiles.
 */
function bestCornerPoint(zone, zoom, fromLat, fromLon) {
    const tileSet = new Set(zone.map(t => t.key));
    const n = Math.pow(2, zoom);
    const INSET_LAT = INSET_M / 111320;

    // Map corner key "cx,cy" → {lat, lon, score}
    // A corner (cx, cy) is shared by tiles (cx-1,cy-1), (cx,cy-1), (cx-1,cy), (cx,cy).
    const corners = new Map();

    for (const t of zone) {
        // Each tile has 4 corners: (x,y), (x+1,y), (x,y+1), (x+1,y+1)
        for (const [cx, cy] of [[t.x, t.y], [t.x+1, t.y], [t.x, t.y+1], [t.x+1, t.y+1]]) {
            const key = `${cx},${cy}`;
            if (!corners.has(key)) {
                // Compute exact lat/lon for this grid corner
                const lat = Math.atan(Math.sinh(Math.PI * (1 - 2 * cy / n))) * 180 / Math.PI;
                const lon = cx / n * 360 - 180;
                corners.set(key, { lat, lon, score: 0, cx, cy });
            }
            // Count how many zone tiles this corner touches
            // (the 4 tiles that share corner (cx,cy) are (cx-1,cy-1),(cx,cy-1),(cx-1,cy),(cx,cy))
            let score = 0;
            for (const [dx, dy] of [[0,0],[1,0],[0,1],[1,1]]) {
                if (tileSet.has(`${cx - dx},${cy - dy}`)) score++;
            }
            corners.get(key).score = Math.max(corners.get(key).score, score);
        }
    }

    // Pick best corner: highest score, tie-break by proximity to fromLat/fromLon
    let best = null;
    for (const c of corners.values()) {
        if (!best || c.score > best.score ||
            (c.score === best.score &&
             Math.hypot(c.lat - fromLat, (c.lon - fromLon) * Math.cos(fromLat * Math.PI / 180)) <
             Math.hypot(best.lat - fromLat, (best.lon - fromLon) * Math.cos(fromLat * Math.PI / 180)))) {
            best = c;
        }
    }

    if (!best) {
        // Fallback: use first tile's center
        return { lat: zone[0].lat, lon: zone[0].lon };
    }

    // Inset the corner ~5 m toward the zone centroid so we're safely inside all tiles.
    const centLat = zone.reduce((s, t) => s + t.lat, 0) / zone.length;
    const centLon = zone.reduce((s, t) => s + t.lon, 0) / zone.length;
    const dLat = centLat - best.lat;
    const dLon = centLon - best.lon;
    const dist = Math.hypot(dLat, dLon * Math.cos(best.lat * Math.PI / 180)) || 1;
    const insetLon = INSET_M / (111320 * Math.cos(best.lat * Math.PI / 180));

    return {
        lat: best.lat + (dLat / dist) * INSET_LAT,
        lon: best.lon + (dLon / dist) * insetLon,
    };
}

// ── Flood-fill zone detection ───────────────────────────────────

// Caps how large a single contiguous unclaimed region is allowed to grow
// before it's split into multiple zones. Without this, one big unbroken
// swath of unridden tiles (common right after a fresh area opens up)
// flood-fills into a single "zone" — but each zone only ever contributes
// one waypoint (bestCornerPoint, which itself only scores ~4 tiles at the
// chosen corner) to the route. The zone's full tile count still drives its
// score, so an enormous zone out-competes everything else for a route slot
// while the road route can only physically sweep a sliver of it, leaving
// the rest of that same contiguous area — tiles just one or two off the
// plotted path — unclaimed. Chunking a big region into capped-size zones
// gives the insertion tour multiple independent waypoints spread across it
// instead of collapsing it to one.
//
// The cap is stop-sized: one waypoint realistically claims the few tiles
// around its corner plus what the approach/departure legs cross, so ~6.
// At 40, a 30-tile unclaimed block was a single stop scored as worth 30
// tiles; the road route tagged its corner, claimed a handful, and skirted
// the rest. At 6 the same block is several stops the insertion tour can
// thread together, so the route rides through it — and each zone's score
// matches what its stop actually claims.
const MAX_ZONE_TILES = 6;

function floodFillZones(tiles) {
    const lookup = new Map();
    for (const t of tiles) lookup.set(t.key, t);

    const visited = new Set();
    const zones = [];

    for (const t of tiles) {
        if (visited.has(t.key)) continue;

        const zone = [];
        const queue = [t];
        visited.add(t.key);

        while (queue.length > 0 && zone.length < MAX_ZONE_TILES) {
            const curr = queue.shift();
            zone.push(curr);

            for (const [dx, dy] of [[0,1],[0,-1],[1,0],[-1,0]]) {
                const nk = `${curr.x + dx},${curr.y + dy}`;
                if (!visited.has(nk) && lookup.has(nk)) {
                    visited.add(nk);
                    queue.push(lookup.get(nk));
                }
            }
        }
        // Tiles still queued when the cap hit belong to the same contiguous
        // region but weren't consumed by this zone — release them so the
        // outer loop starts fresh (still spatially adjacent) zones from them
        // instead of the whole region collapsing into one oversized zone.
        for (const leftover of queue) {
            visited.delete(leftover.key);
        }

        const centroid = {
            lat: zone.reduce((s, t) => s + t.lat, 0) / zone.length,
            lon: zone.reduce((s, t) => s + t.lon, 0) / zone.length,
        };
        zones.push({ tiles: zone, centroid });
    }
    return zones;
}

// ── Reward-weighted cheapest-insertion tour construction (#450) ─

// Candidate pool size per grid per quadrant (see optimize()). The tour
// builder's cost is roughly pool × tour-length per insertion, with cheap
// early-outs, so a few hundred stays well under a second per quadrant.
const MAX_POOL_PER_GRID = 160;
const MAX_POOL_PER_GRID_BOTH = 110;
// Most stops one tour may have. ORS (and /api/exploration/route) take at
// most 50 waypoints; this leaves room for start/end plus Phase 2's
// near-route pickups (explore.js).
const MAX_TOUR_STOPS = 40;

// Roads are longer than straight lines. The tour is planned in straight-line
// km, so the distance budget is scaled down by this factor to land the real
// road route near (not 30% over) the rider's target.
const ROAD_DETOUR_FACTOR = 1.3;

// How far over the target distance the constructed tour may run before a
// candidate insertion is rejected for blowing the budget.
const INSERTION_DISTANCE_TOLERANCE = 1.15;

// A candidate must add at least this many new tiles per km of extra travel
// to be worth inserting at all — as a fraction of the "fresh ground" rate
// (riding straight through unexplored tiles claims ~1 tile per tile-width).
// Scaling by tile size matters: the old fixed 0.15 tiles/km floor meant
// accepting ~7 km of detour for a single squadratinho, which is how routes
// ended up spending most of their distance on already-claimed roads. The
// target distance is a ceiling, not a quota: once nothing clears this bar
// the tour stops, even if budget remains.
const MIN_YIELD_FRACTION = 0.2;

// Pockets within this distance of a candidate count toward its cluster value
// (see constructInsertionTour). At least 3 tile-widths, so it scales up for
// squadrats.
const CLUSTER_RADIUS_KM = 1.0;

/** Side length (km) of one tile at `zoom` and latitude `lat`. */
function tileSideKm(zoom, lat) {
    return 40075.016686 * Math.cos(lat * Math.PI / 180) / Math.pow(2, zoom);
}

/** Minimum new tiles per km of insertion cost for a candidate at `zoom`. */
function minTilesPerKm(zoom, lat) {
    return MIN_YIELD_FRACTION / tileSideKm(zoom, lat);
}

/**
 * Build a tour by greedy cheapest insertion instead of distance-minimizing
 * TSP (#450). Minimizing distance is the wrong objective when the goal is
 * maximizing distinct tiles per distance budget: when candidates sit roughly
 * along one ray from `start`, the distance-optimal tour is "farthest zone,
 * straight back," which retraces already-claimed tiles on the return leg.
 *
 * Starts from an empty tour and repeatedly inserts whichever remaining
 * candidate scores highest — tiles gained per km of extra travel the
 * insertion costs — at whichever position in the tour is cheapest. It used
 * to seed the tour with the single *farthest* candidate, which locked in a
 * long transit leg (and usually an out-and-back spur) before any value
 * comparison happened. Candidates whose insertion would blow the budget or
 * fall under the per-zoom yield floor are skipped (not a reason to stop
 * considering smaller, cheaper ones); the tour ends when nothing qualifies.
 *
 * `visitedSetsByZoom` (Map<zoom, Set<tileKey>>) seeds a running "claimed
 * tiles" set per zoom (#451): after each insertion, the tiles along that
 * leg's approach/departure corridor are added to the running set, so a later
 * candidate whose approach path would retrace a corridor an earlier leg in
 * *this same tour* already claimed is penalised the same way retracing
 * historically-ridden tiles already is — not just against ride history.
 */
function constructInsertionTour(start, end, candidates, distanceKm, optimizeFor, visitedSetsByZoom) {
    if (candidates.length === 0) return [];

    const budgetKm = distanceKm * INSERTION_DISTANCE_TOLERANCE / ROAD_DETOUR_FACTOR;
    const closePoint = end || start;

    // "Claimed" = ride history OR legs already in this tour. Checked as two
    // sets instead of copying the (often several-hundred-thousand-entry)
    // history set into a fresh Set per tour.
    const EMPTY = new Set();
    const tourClaimedByZoom = new Map();
    const tourClaimedFor = (zoom) => {
        if (!tourClaimedByZoom.has(zoom)) tourClaimedByZoom.set(zoom, new Set());
        return tourClaimedByZoom.get(zoom);
    };
    const historyFor = (zoom) => visitedSetsByZoom?.get(zoom) || EMPTY;
    const claimLeg = (fromPoint, toPoint, zoom) => {
        const claimed = tourClaimedFor(zoom);
        for (const k of legKeys(fromPoint, toPoint, zoom)) claimed.add(k);
    };

    // Flat km coordinates around the start: at these distances (tens of km)
    // the equirectangular error is negligible, and it replaces the spherical
    // trig of haversineKm in the hot insertion loop.
    const kmPerDegLat = 111.32;
    const kmPerDegLon = 111.32 * Math.cos(start.lat * Math.PI / 180);
    const xyOf = (p) => {
        if (p._x === undefined) { p._x = p.lon * kmPerDegLon; p._y = p.lat * kmPerDegLat; }
        return p;
    };
    const fastKm = (a, b) => Math.hypot(xyOf(a)._x - xyOf(b)._x, a._y - b._y);
    // A leg's sampled tile keys depend only on its two endpoints, which are
    // stable objects (start/end/candidate points) — cache them, since the
    // same legs are re-scored on every insertion round and the trig-heavy
    // sampling dominated the worker's runtime.
    const legKeyCache = new Map();
    const legKeys = (fromPoint, toPoint, zoom) => {
        let byTo = legKeyCache.get(fromPoint);
        if (!byTo) { byTo = new Map(); legKeyCache.set(fromPoint, byTo); }
        const cacheKey = toPoint;
        let keys = byTo.get(cacheKey);
        if (!keys || keys.zoom !== zoom) {
            keys = sampleCorridorTileKeys(fromPoint.lat, fromPoint.lon, toPoint.lat, toPoint.lon, zoom);
            keys.zoom = zoom;
            byTo.set(cacheKey, keys);
        }
        return keys;
    };
    const legOverlap = (fromPoint, toPoint, zoom) => {
        const history = historyFor(zoom), tourClaimed = tourClaimedFor(zoom);
        let count = 0;
        for (const k of legKeys(fromPoint, toPoint, zoom)) if (history.has(k) || tourClaimed.has(k)) count++;
        return count;
    };

    // 'efficiency' weighs candidates strictly by tiles gained per km of
    // insertion cost. 'tiles' (default) still needs cost to compare
    // candidates and enforce the budget, but favors raw new-tile count more
    // strongly by discounting cost's influence on the score.
    const costExponent = optimizeFor === 'efficiency' ? 1 : 0.4;
    const floorByZoom = new Map();
    const floorFor = (zoom) => {
        if (!floorByZoom.has(zoom)) floorByZoom.set(zoom, minTilesPerKm(zoom, start.lat));
        return floorByZoom.get(zoom);
    };

    const remaining = [...candidates];
    let tour = [];
    let tourKm = fastKm(start, closePoint);

    // Cluster value. Pockets are stop-sized (a few tiles), so on its own a
    // pocket several km out almost never pays for the ride there — and the
    // first stop of any tour pays for the whole trip out and back. Judged
    // one at a time, a well-ridden home area produced *empty* tours (0.0 mi
    // routes) even with 40-tile clusters of pockets 5–9 km away. So each
    // candidate is also credited with the not-yet-inserted pockets near it:
    // the floor asks whether reaching it pays off once its neighbours (which
    // then become cheap insertions) are counted, and the ranking gives
    // neighbours half weight so rich clusters are preferred to lone pockets.
    const neighboursOf = new Map();
    for (const c of remaining) {
        const radiusKm = Math.max(CLUSTER_RADIUS_KM, 3 * tileSideKm(c.zoom, start.lat));
        neighboursOf.set(c, remaining.filter(o => o !== c && o.zoom === c.zoom &&
            fastKm(c.point, o.point) <= radiusKm));
    }
    const inTour = new Set();
    const neighbourTiles = (c) => {
        let sum = 0;
        for (const o of neighboursOf.get(c)) if (!inTour.has(o)) sum += o.tiles.length;
        return sum;
    };

    while (remaining.length > 0 && tour.length < MAX_TOUR_STOPS) {
        let best = null;
        for (let i = 0; i < remaining.length; i++) {
            const cand = remaining[i];
            const ownTiles = cand.tiles.length;
            const nbrTiles = neighbourTiles(cand);
            const potential = ownTiles + nbrTiles;            // for the floor
            const rawTiles = ownTiles + 0.5 * nbrTiles;        // for ranking
            const floor = floorFor(cand.zoom);
            for (let pos = 0; pos <= tour.length; pos++) {
                const prev = pos === 0 ? start : tour[pos - 1].point;
                const next = pos === tour.length ? closePoint : tour[pos].point;
                const insertCost = fastKm(prev, cand.point) + fastKm(cand.point, next) - fastKm(prev, next);
                const cost = Math.max(insertCost, 0.01);

                // Cheap early-outs before the (much costlier) corridor
                // overlap sampling: over budget, or can't clear the floor /
                // beat the current best even with zero overlap.
                if (tourKm + insertCost > budgetKm) continue;
                if (potential / cost < floor) continue;
                const costTerm = Math.pow(cost, costExponent);
                if (best && rawTiles / costTerm <= best.score) continue;

                const overlap = legOverlap(prev, cand.point, cand.zoom) + legOverlap(cand.point, next, cand.zoom);
                // Overlap only ranks candidates; the yield floor above uses
                // raw tiles, since insertCost already charges for distance
                // and in a densely-ridden area every approach crosses
                // claimed tiles — penalising both would reject everything.
                const effectiveTiles = Math.max(rawTiles - OVERLAP_PENALTY_WEIGHT * overlap, 0.1);

                const score = effectiveTiles / costTerm;
                if (!best || score > best.score) {
                    best = { i, pos, score, prev, next, insertCost };
                }
            }
        }
        if (!best) break;

        const chosen = remaining[best.i];
        claimLeg(best.prev, chosen.point, chosen.zoom);
        claimLeg(chosen.point, best.next, chosen.zoom);

        tour.splice(best.pos, 0, chosen);
        tourKm += best.insertCost;
        remaining.splice(best.i, 1);
        inTour.add(chosen);
    }

    return tour;
}

// ── Grow übersquadrat / Grow yard (#638, #639) ──────────────────
//
// What to target comes from the planner-agnostic objective functions in
// explore-objectives.js; this section only turns targets into stops and
// orders them (the part own-router will replace).

// A mandatory set can hold more stops than a free-form tour: the backend
// chunks long waypoint lists (/api/exploration/route takes up to 250).
const MAX_MANDATORY_STOPS = 120;
// Yard-gain tiles per quadrant turned into stops (highest gain first), and
// bridges scored per run. Bounds worker CPU at zoom 17.
const YARD_TILE_CAP = 400;
const YARD_BRIDGE_LIMIT = 12;

/**
 * Group tiles into stops one waypoint can claim: tiles sharing a grid
 * corner (up to 4), most-shared corners first. Each stop is
 * {point, tiles, zoom}, the same shape as a tour zone. `tiles` are
 * {key, x, y, lat, lon}.
 */
function cornerStops(tiles, zoom, from) {
    const byCorner = new Map();
    for (const t of tiles) {
        for (const [cx, cy] of [[t.x, t.y], [t.x + 1, t.y], [t.x, t.y + 1], [t.x + 1, t.y + 1]]) {
            const k = `${cx},${cy}`;
            if (!byCorner.has(k)) byCorner.set(k, []);
            byCorner.get(k).push(t);
        }
    }
    const order = [...byCorner.values()].sort((a, b) => b.length - a.length ||
        haversineKm(from.lat, from.lon, a[0].lat, a[0].lon) - haversineKm(from.lat, from.lon, b[0].lat, b[0].lon));
    const taken = new Set();
    const stops = [];
    for (const group of order) {
        const live = group.filter(t => !taken.has(t.key));
        if (live.length === 0) continue;
        live.forEach(t => taken.add(t.key));
        stops.push({ point: bestCornerPoint(live, zoom, from.lat, from.lon), tiles: live, zoom });
    }
    return stops;
}

/** Tile objects for [[x, y]] pairs at `zoom`. */
function tileObjects(pairs, zoom) {
    return pairs.map(([x, y]) => ({ key: `${x},${y}`, x, y, lat: tileCenterLat(y, zoom), lon: tileCenterLon(x, zoom) }));
}

/** `stops` inserted one by one at their cheapest positions in `tour`
 *  (a stop list between start and closePoint). Returns {tour, addedKm}. */
function insertStops(tour, stops, start, closePoint) {
    const out = tour.slice();
    let added = 0;
    for (const s of stops) {
        let bestPos = 0, bestCost = Infinity;
        for (let pos = 0; pos <= out.length; pos++) {
            const prev = pos === 0 ? start : out[pos - 1].point;
            const next = pos === out.length ? closePoint : out[pos].point;
            const cost = haversineKm(prev.lat, prev.lon, s.point.lat, s.point.lon) +
                haversineKm(s.point.lat, s.point.lon, next.lat, next.lon) -
                haversineKm(prev.lat, prev.lon, next.lat, next.lon);
            if (cost < bestCost) { bestCost = cost; bestPos = pos; }
        }
        out.splice(bestPos, 0, s);
        added += bestCost;
    }
    return { tour: out, addedKm: added };
}

/**
 * Greedy cheapest insertion of multi-stop targets by value per added km.
 * `valueOf(target)` is re-asked every round (a yard target's value drops
 * once a neighbour is collected); `onInsert(target)` tells the scorer it
 * was taken. A target's stops go in together or not at all, so a bridge
 * is only taken whole. With `useFloor`, a target must clear the per-zoom
 * yield floor counting not-yet-taken targets within the cluster radius
 * (the same cluster idea as constructInsertionTour). Returns the stops in
 * tour order.
 */
function constructObjectiveTour(start, end, targets, distanceKm, opts) {
    const { valueOf, onInsert = () => {}, useFloor = true, maxStops = MAX_TOUR_STOPS } = opts;
    const budgetKm = distanceKm * INSERTION_DISTANCE_TOLERANCE / ROAD_DETOUR_FACTOR;
    const closePoint = end || start;
    let tour = [];
    let tourKm = haversineKm(start.lat, start.lon, closePoint.lat, closePoint.lon);
    const remaining = targets.slice();
    const anchor = (t) => t.stops[0].point;
    const firstValue = new Map(targets.map(t => [t, valueOf(t)]));
    const neighbours = new Map();
    if (useFloor) {
        for (const t of targets) {
            const radiusKm = Math.max(CLUSTER_RADIUS_KM, 3 * tileSideKm(t.zoom, start.lat));
            neighbours.set(t, targets.filter(o => o !== t &&
                haversineKm(anchor(t).lat, anchor(t).lon, anchor(o).lat, anchor(o).lon) <= radiusKm));
        }
    }
    const taken = new Set();
    while (remaining.length > 0) {
        let best = null;
        for (let i = 0; i < remaining.length; i++) {
            const t = remaining[i];
            if (tour.length + t.stops.length > maxStops) continue;
            const value = valueOf(t);
            if (!(value > 0)) continue;
            const plan = insertStops(tour, t.stops, start, closePoint);
            if (tourKm + plan.addedKm > budgetKm) continue;
            const cost = Math.max(plan.addedKm, 0.01);
            if (useFloor) {
                let potential = value;
                for (const o of neighbours.get(t)) if (!taken.has(o)) potential += firstValue.get(o) || 0;
                if (potential / cost < minTilesPerKm(t.zoom, start.lat)) continue;
            }
            const score = value / cost;
            if (!best || score > best.score) best = { i, score, plan };
        }
        if (!best) break;
        const t = remaining.splice(best.i, 1)[0];
        tour = best.plan.tour;
        tourKm += best.plan.addedKm;
        taken.add(t);
        onInsert(t);
    }
    return tour;
}

/**
 * Route a mandatory stop set (#638). If every stop fits the distance
 * (farthest-first cheapest insertion, a good TSP heuristic), all of them;
 * otherwise as many tiles as fit, best tiles per km first.
 * Returns {tour, complete}.
 */
function constructMandatoryTour(start, end, stops, distanceKm) {
    const closePoint = end || start;
    const budgetKm = distanceKm * INSERTION_DISTANCE_TOLERANCE / ROAD_DETOUR_FACTOR;
    const farFirst = stops.slice().sort((a, b) =>
        haversineKm(start.lat, start.lon, b.point.lat, b.point.lon) -
        haversineKm(start.lat, start.lon, a.point.lat, a.point.lon));
    const all = insertStops([], farFirst, start, closePoint);
    const allKm = all.addedKm + haversineKm(start.lat, start.lon, closePoint.lat, closePoint.lon);
    if (allKm <= budgetKm && stops.length <= MAX_MANDATORY_STOPS) return { tour: all.tour, complete: true };
    const tour = constructObjectiveTour(start, end, stops.map(s => ({ stops: [s], zoom: s.zoom })), distanceKm, {
        valueOf: t => t.stops[0].tiles.length, useFloor: false, maxStops: MAX_MANDATORY_STOPS,
    });
    return { tour, complete: false };
}

/** #638: one route through the chosen square's missing tiles. */
function optimizeUbersquadrat({ start, end, distanceKm, effectiveShape, coverage, objective }) {
    reportProgress('Planning a route through the square’s missing tiles…');
    const zoom = objective.zoom;
    const visited = new Set(Object.keys(coverage.visited || {}));
    const isRoadless = buildRoadlessLookup(coverage.roadless_runs);
    const all = tileObjects(objective.missing || [], zoom);
    const water = all.filter(t => isRoadless(t.x, t.y)).length;
    if (water > 0) {
        throw new Error(`That square has ${water} open-water tile${water === 1 ? '' : 's'} and can never be completed — pick another`);
    }
    // Tiles ridden since the candidates were computed don't need a stop.
    const targets = all.filter(t => !visited.has(t.key));
    if (targets.length === 0) return { totalRoutes: 0, stats: { unvisited: 0, zones: 0 } };

    const stops = cornerStops(targets, zoom, start);
    const { tour, complete } = constructMandatoryTour(start, end, stops, distanceKm);
    if (tour.length === 0) {
        return { totalRoutes: 0, stats: { unvisited: targets.length, zones: stops.length, reachable: 0 } };
    }
    const planned = tour.reduce((sum, s) => sum + s.tiles.length, 0) + (all.length - targets.length);
    const centre = { lat: tileCenterLat(objective.y + (objective.side - 1) / 2, zoom), lon: tileCenterLon(objective.x + (objective.side - 1) / 2, zoom) };
    const direction = quadrantFor(bearingDeg(start.lat, start.lon, centre.lat, centre.lon));
    const ordered = tour.map(s => ({ lat: s.point.lat, lon: s.point.lon, tiles: s.tiles.length, mandatory: true }));
    const claimed = tour.flatMap(s => s.tiles.map(t => ({ x: t.x, y: t.y })));
    post({
        type: 'route',
        route: {
            direction,
            shape: effectiveShape,
            waypoints: ordered,
            windLabel: null,
            newTilesByZoom: [{ zoom, tiles: claimed }],
            objective: {
                kind: 'ubersquadrat', zoom, side: objective.side, x: objective.x, y: objective.y,
                missing: all.map(t => [t.x, t.y]), planned, total: all.length, complete,
            },
            stats: {
                waypoints: ordered.length,
                zones: tour.length,
                unvisited: claimed.length,
                breakdown: null,
                distanceKm: routeDistance(start, ordered, end) * ROAD_DETOUR_FACTOR,
            },
        },
        // Stops that didn't fit: Phase 2's 'match' mode may pull them in.
        candidates: stops.filter(s => !tour.includes(s))
            .map(s => ({ lat: s.point.lat, lon: s.point.lon, tiles: s.tiles.length })),
    });
    return { totalRoutes: 1, stats: { unvisited: targets.length, zones: stops.length, reachable: stops.length } };
}

/**
 * #639: yard model for the objective grid plus every reachable tile's
 * marginal gain and the bridges, scored once per run. Only tiles at least
 * two tiles inside the loaded coverage are scored: the gain looks two
 * tiles out, and status beyond the coverage is unknown.
 */
function prepareYardPlan(objective, grids) {
    const Obj = self.ExploreObjectives;
    if (!Obj) throw new Error('Yard scoring is unavailable (module failed to load)');
    const g = grids.find(gr => gr.zoom === objective.zoom);
    if (!g) throw new Error('Coverage for the target grid is not loaded');
    const model = Obj.createYardModel({
        has: g.visitedSet, isRoadless: g.isRoadless, inputs: Obj.yardInputsFromServer(objective.components),
    });
    const r = g.tileRange;
    const range = { minX: r.minX + 2, maxX: r.maxX - 2, minY: r.minY + 2, maxY: r.maxY - 2 };
    const safe = (t) => t.x >= range.minX && t.x <= range.maxX && t.y >= range.minY && t.y <= range.maxY;
    const reachable = g.reachableTiles.filter(safe);
    const reachKeys = new Set(reachable.map(t => t.key));
    const byKey = new Map(reachable.map(t => [t.key, t]));
    const gainTiles = Obj.yardTileGains(model, reachable).map(gt => ({ ...byKey.get(`${gt.x},${gt.y}`), gain: gt.gain }));
    const bridges = Obj.findBridges(model, {
        range, canCollect: (x, y) => reachKeys.has(`${x},${y}`), limit: YARD_BRIDGE_LIMIT,
    });
    return { zoom: g.zoom, model, gainTiles, bridges };
}

/** One quadrant's yard tour: tiles with yard gain (as corner stops) and
 *  bridges in the scan directions, by gain per km, re-scored after each
 *  pick. Returns {pool, selected, objectiveInfo}. */
function planYardTour(plan, start, end, distanceKm, scanDirs) {
    const { zoom, model } = plan;
    const inDirs = (p) => scanDirs.includes(quadrantFor(bearingDeg(start.lat, start.lon, p.lat, p.lon)));
    const tiles = plan.gainTiles.filter(inDirs).slice(0, YARD_TILE_CAP);
    const targets = cornerStops(tiles, zoom, start).map(s => ({ stops: [s], zoom }));
    for (const b of plan.bridges) {
        const bt = tileObjects(b.tiles, zoom);
        const centroid = { lat: bt.reduce((s, t) => s + t.lat, 0) / bt.length, lon: bt.reduce((s, t) => s + t.lon, 0) / bt.length };
        if (!inDirs(centroid)) continue;
        targets.push({ stops: cornerStops(bt, zoom, start), zoom, bridge: b });
    }
    const pool = targets.flatMap(t => t.stops);
    if (targets.length === 0) return { pool, selected: [], objectiveInfo: null };
    const xy = (t) => t.stops.flatMap(s => s.tiles.map(tile => [tile.x, tile.y]));
    model.reset();
    let bridges = 0;
    const selected = constructObjectiveTour(start, end, targets, distanceKm, {
        valueOf: t => model.gain(xy(t)),
        onInsert: t => { model.commit(xy(t)); if (t.bridge) bridges++; },
    });
    const objectiveInfo = { kind: 'yard', zoom, before: model.baseYard(), after: model.yardSize(), bridges };
    model.reset();
    return { pool, selected, objectiveInfo };
}

function routeDistance(start, waypoints, end) {
    let total = 0;
    let prev = start;
    for (const wp of waypoints) {
        total += haversineKm(prev.lat, prev.lon, wp.lat, wp.lon);
        prev = wp;
    }
    if (end) {
        total += haversineKm(prev.lat, prev.lon, end.lat, end.lon);
    } else {
        total += haversineKm(prev.lat, prev.lon, start.lat, start.lon);
    }
    return total;
}

// ── Haversine ───────────────────────────────────────────────────

function haversineKm(lat1, lon1, lat2, lon2) {
    const R = 6371;
    const dLat = (lat2 - lat1) * Math.PI / 180;
    const dLon = (lon2 - lon1) * Math.PI / 180;
    const a = Math.sin(dLat / 2) ** 2 +
              Math.cos(lat1 * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180) *
              Math.sin(dLon / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(a));
}
