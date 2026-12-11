/**
 * explore-objectives.js — yard and übersquadrat objective functions for
 * Explore's "Grow yard" (#639) and "Grow übersquadrat" (#638) modes, epic #641.
 *
 * Planner-agnostic on purpose. Nothing here routes, orders stops or knows
 * about waypoints: each function takes a collected-tile lookup, a water
 * (roadless) lookup and candidate tiles, and returns target tiles and their
 * value. Today's exploration-worker.js (Phase 1) and the coming own-router
 * planner (plans/own-router/ARCHITECTURE.md §4.3, stage 2 "cluster
 * selection") can both call them, so the scoring isn't rewritten when the
 * planner is.
 *
 * Squadrats rules:
 *   - yard: the largest 4-connected group of collected tiles whose four
 *     N/E/S/W neighbours are all collected ("interior" tiles);
 *   - übersquadrat: the largest fully collected n×n square.
 * Open water (roadless_runs, #604) can never be collected, so a square with
 * an uncollected water tile is unattainable and dropped, and a tile next to
 * uncollected water never becomes interior, so it never counts as yard gain.
 *
 * Both are global properties of the whole ride history, and the browser
 * only holds coverage for the loaded area. So the inputs that need the
 * whole history come from the server (src/coverage_tracker.py):
 *   - GET /api/exploration/yard-components: interior tiles in a window,
 *     labelled by component, with each component's full-history size;
 *   - GET /api/exploration/ubersquadrat-candidates: next-size squares near a
 *     window with their missing tiles.
 * yardInputsFromVisited() and enumerateSquares() compute the same inputs from
 * a collected-tile set directly, for callers that hold the full history (and
 * for the property tests).
 *
 * Tiles are [x, y] arrays or {x, y} objects; keys are "x,y" strings.
 * UMD: a <script> exposes window.ExploreObjectives, the worker importScripts
 * it (self.ExploreObjectives), node tests require() it.
 */
(function (root) {
    'use strict';

    const N4 = [[1, 0], [-1, 0], [0, 1], [0, -1]];
    const key = (x, y) => x + ',' + y;
    const parseKey = (k) => {
        const i = k.indexOf(',');
        return [+k.slice(0, i), +k.slice(i + 1)];
    };
    const xyOf = (t) => (Array.isArray(t) ? t : [t.x, t.y]);
    const NEVER = () => false;

    /** (x, y) -> collected?, from a Set of keys, a {"x,y": ...} object or a
     *  function. */
    function toHas(visited) {
        if (typeof visited === 'function') return visited;
        if (visited instanceof Set) return (x, y) => visited.has(key(x, y));
        if (visited && typeof visited === 'object') {
            return (x, y) => Object.prototype.hasOwnProperty.call(visited, key(x, y));
        }
        return NEVER;
    }

    // ── Tile geometry ────────────────────────────────────────────

    function tileCentre(x, y, zoom) {
        const n = Math.pow(2, zoom);
        const lat = Math.atan(Math.sinh(Math.PI * (1 - 2 * (y + 0.5) / n))) * 180 / Math.PI;
        return { lat, lon: (x + 0.5) / n * 360 - 180 };
    }

    function tileSideKm(zoom, lat) {
        return 40075.016686 * Math.cos(lat * Math.PI / 180) / Math.pow(2, zoom);
    }

    function haversineKm(a, b) {
        const dLat = (b.lat - a.lat) * Math.PI / 180;
        const dLon = (b.lon - a.lon) * Math.PI / 180;
        const h = Math.sin(dLat / 2) ** 2 +
            Math.cos(a.lat * Math.PI / 180) * Math.cos(b.lat * Math.PI / 180) * Math.sin(dLon / 2) ** 2;
        return 2 * 6371 * Math.asin(Math.sqrt(h));
    }

    // ── Yard ─────────────────────────────────────────────────────

    /**
     * Yard inputs from a collected-tile set: interior tiles labelled by
     * component, component sizes, and the yard (largest component; the
     * first found on a tie, as findYard does). Exact only when `visited`
     * holds the full history around the tiles that will be scored.
     * Returns {interior: Map<key, id>, sizes: [size by id], yardComponent,
     * yardSize}.
     */
    function yardInputsFromVisited(visited) {
        const has = toHas(visited);
        const keys = visited instanceof Set ? [...visited] : Object.keys(visited || {});
        const interiorKeys = [];
        for (const k of keys) {
            const [x, y] = parseKey(k);
            if (has(x + 1, y) && has(x - 1, y) && has(x, y + 1) && has(x, y - 1)) interiorKeys.push(k);
        }
        const isInterior = new Set(interiorKeys);
        const interior = new Map();
        const sizes = [];
        let yardComponent = null;
        for (const start of interiorKeys) {
            if (interior.has(start)) continue;
            const id = sizes.length;
            interior.set(start, id);
            const stack = [start];
            let size = 0;
            while (stack.length) {
                const [x, y] = parseKey(stack.pop());
                size++;
                for (const [dx, dy] of N4) {
                    const nk = key(x + dx, y + dy);
                    if (isInterior.has(nk) && !interior.has(nk)) { interior.set(nk, id); stack.push(nk); }
                }
            }
            sizes.push(size);
            if (yardComponent === null || size > sizes[yardComponent]) yardComponent = id;
        }
        return { interior, sizes, yardComponent, yardSize: yardComponent === null ? 0 : sizes[yardComponent] };
    }

    /** Yard inputs from GET /api/exploration/yard-components. */
    function yardInputsFromServer(data) {
        const interior = new Map();
        for (const [y, x0, x1, id] of (data && data.interior_runs) || []) {
            for (let x = x0; x <= x1; x++) interior.set(key(x, y), id);
        }
        return {
            interior,
            sizes: ((data && data.components) || []).slice(),
            yardComponent: data && data.yard_component != null ? data.yard_component : null,
            yardSize: (data && data.yard_size) || 0,
        };
    }

    /**
     * Incremental yard scorer over `inputs` (see yardInputsFrom*).
     *
     * Collecting tiles never removes an interior tile, and only the new
     * tiles and their four neighbours can become interior. Each new interior
     * tile joins the components it touches (union-find over new tiles and
     * component ids), so a group's size is its new tiles plus the
     * full-history sizes of the components it merges. The new yard is the
     * larger of the old one and the biggest such group, and the cost is
     * O(new tiles), not a flood fill over the history.
     *
     * `has` (collected lookup) must be exact within two tiles of anything
     * scored, and `inputs.interior` must cover one tile around that.
     * Uncollected water (`isRoadless`) is never collected, so it never makes
     * a neighbour interior.
     *
     * The model keeps a committed set (commit()) so a greedy planner can
     * re-score the rest after each pick: gain() is always relative to it.
     */
    function createYardModel({ has: hasIn, isRoadless = NEVER, inputs }) {
        const has = toHas(hasIn);
        const { interior, sizes } = inputs;
        const baseYard = inputs.yardSize || 0;
        let committed = new Set();
        let committedYard = baseYard;

        /** Keys of `tiles` that collecting would actually add. */
        function addable(tiles) {
            const out = [];
            for (const t of tiles || []) {
                const [x, y] = xyOf(t);
                if (has(x, y) || isRoadless(x, y)) continue;
                out.push(key(x, y));
            }
            return out;
        }

        /** Yard size with every key of `added` collected on top of history. */
        function evaluate(added) {
            if (added.size === 0) return baseYard;
            const col = (x, y) => has(x, y) || added.has(key(x, y));
            const around = new Set();
            for (const k of added) {
                const [x, y] = parseKey(k);
                around.add(k);
                for (const [dx, dy] of N4) around.add(key(x + dx, y + dy));
            }
            const fresh = [];
            for (const k of around) {
                if (interior.has(k)) continue;
                const [x, y] = parseKey(k);
                if (col(x, y) && col(x + 1, y) && col(x - 1, y) && col(x, y + 1) && col(x, y - 1)) fresh.push(k);
            }
            if (fresh.length === 0) return baseYard;

            const parent = new Map();
            const find = (a) => {
                let r = a;
                while (parent.get(r) !== r) r = parent.get(r);
                while (parent.get(a) !== r) { const next = parent.get(a); parent.set(a, r); a = next; }
                return r;
            };
            const union = (a, b) => {
                if (!parent.has(b)) parent.set(b, b);
                const ra = find(a), rb = find(b);
                if (ra !== rb) parent.set(ra, rb);
            };
            const freshSet = new Set(fresh);
            for (const k of fresh) parent.set('t' + k, 't' + k);
            for (const k of fresh) {
                const [x, y] = parseKey(k);
                for (const [dx, dy] of N4) {
                    const nk = key(x + dx, y + dy);
                    if (freshSet.has(nk)) union('t' + k, 't' + nk);
                    else if (interior.has(nk)) union('t' + k, 'c' + interior.get(nk));
                }
            }
            const groupSize = new Map();
            for (const node of parent.keys()) {
                const r = find(node);
                const add = node[0] === 't' ? 1 : (sizes[+node.slice(1)] || 0);
                groupSize.set(r, (groupSize.get(r) || 0) + add);
            }
            let best = baseYard;
            for (const s of groupSize.values()) if (s > best) best = s;
            return best;
        }

        return {
            /** Yard size before anything was collected. */
            baseYard: () => baseYard,
            /** Yard size with the committed tiles collected. */
            yardSize: () => committedYard,
            /** Yard growth from also collecting `tiles`, on top of the
             *  committed ones. */
            gain(tiles) {
                const extra = addable(tiles).filter(k => !committed.has(k));
                if (extra.length === 0) return 0;
                const all = new Set(committed);
                for (const k of extra) all.add(k);
                return evaluate(all) - committedYard;
            },
            /** Yard growth from collecting `tiles` alone (ignores commits). */
            gainFromBase(tiles) {
                return evaluate(new Set(addable(tiles))) - baseYard;
            },
            commit(tiles) {
                for (const k of addable(tiles)) committed.add(k);
                committedYard = evaluate(committed);
            },
            reset() {
                committed = new Set();
                committedYard = baseYard;
            },
            committedTiles: () => [...committed].map(parseKey),
            has, isRoadless, inputs,
        };
    }

    /**
     * Marginal yard gain of each candidate tile on its own (#639): the
     * per-tile objective. Returns [{x, y, gain}] with gain >= minGain,
     * biggest first. Water and collected tiles are skipped.
     */
    function yardTileGains(model, tiles, { minGain = 1 } = {}) {
        const out = [];
        for (const t of tiles || []) {
            const [x, y] = xyOf(t);
            const gain = model.gain([[x, y]]);
            if (gain >= minGain) out.push({ x, y, gain });
        }
        out.sort((a, b) => b.gain - a.gain || a.y - b.y || a.x - b.x);
        return out;
    }

    // Min-heap of [cost, key] for findBridges' Dijkstra.
    function heapPush(h, item) {
        h.push(item);
        let i = h.length - 1;
        while (i > 0) {
            const p = (i - 1) >> 1;
            if (h[p][0] <= h[i][0]) break;
            [h[p], h[i]] = [h[i], h[p]];
            i = p;
        }
    }
    function heapPop(h) {
        const top = h[0];
        const last = h.pop();
        if (h.length) {
            h[0] = last;
            let i = 0;
            for (;;) {
                const l = 2 * i + 1, r = l + 1;
                let m = i;
                if (l < h.length && h[l][0] < h[m][0]) m = l;
                if (r < h.length && h[r][0] < h[m][0]) m = r;
                if (m === i) break;
                [h[m], h[i]] = [h[i], h[m]];
                i = m;
            }
        }
        return top;
    }

    /**
     * Bridges (#639): for each interior component other than the yard, the
     * cheapest set of uncollected tiles whose collection joins it to the
     * yard, and how much the yard grows when they are.
     *
     * A join needs a chain of interior tiles, and a tile is interior only
     * when it and its four neighbours are collected. So this is a
     * multi-source Dijkstra over cells from the yard's interior tiles, where
     * entering an interior cell is free and entering any other cell costs
     * the uncollected tiles in it and its four neighbours (infinite when one
     * is water or not collectable). The first time a component is reached,
     * the path's cells give its bridge: the union of their uncollected
     * tiles (overlaps counted once, so it can be cheaper than the path
     * cost). The gain is scored with the model, so it includes anything else
     * the bridge completes.
     *
     * opts: range {minX, maxX, minY, maxY} the search stays inside (keep it
     * two tiles inside where `has` is exact); canCollect(x, y) for
     * uncollected tiles (reach, drawn area); maxTiles path cost limit;
     * limit on bridges returned. Returns [{component, componentSize, tiles:
     * [[x, y]], gain, path: [[x, y]]}], best gain per tile first.
     */
    function findBridges(model, opts = {}) {
        const { range, canCollect = () => true, maxTiles = 40, limit = 8, minComponent = 2 } = opts;
        const { interior, sizes, yardComponent } = model.inputs;
        if (yardComponent == null || !range) return [];
        const has = model.has;
        const inRange = (x, y) => x >= range.minX && x <= range.maxX && y >= range.minY && y <= range.maxY;
        const open = (x, y) => !has(x, y) && !model.isRoadless(x, y) && canCollect(x, y);

        const cellCost = (x, y) => {
            if (interior.has(key(x, y))) return 0;
            let c = 0;
            for (const [dx, dy] of [[0, 0], ...N4]) {
                const tx = x + dx, ty = y + dy;
                if (has(tx, ty)) continue;
                if (!open(tx, ty)) return Infinity;
                c++;
            }
            return c;
        };

        const dist = new Map();
        const prev = new Map();
        const heap = [];
        for (const [k, id] of interior) {
            if (id !== yardComponent) continue;
            const [x, y] = parseKey(k);
            if (!inRange(x, y)) continue;
            dist.set(k, 0);
            heapPush(heap, [0, k]);
        }
        const reached = new Map(); // component -> cell key
        while (heap.length) {
            const [d, k] = heapPop(heap);
            if (d > (dist.get(k) ?? Infinity)) continue;
            const comp = interior.get(k);
            if (comp !== undefined && comp !== yardComponent && !reached.has(comp)) reached.set(comp, k);
            const [x, y] = parseKey(k);
            for (const [dx, dy] of N4) {
                const nx = x + dx, ny = y + dy;
                if (!inRange(nx, ny)) continue;
                const nd = d + cellCost(nx, ny);
                if (nd > maxTiles) continue;
                const nk = key(nx, ny);
                if (nd < (dist.get(nk) ?? Infinity)) {
                    dist.set(nk, nd);
                    prev.set(nk, k);
                    heapPush(heap, [nd, nk]);
                }
            }
        }

        const out = [];
        const seenSets = new Set();
        for (const [comp, endKey] of reached) {
            if ((sizes[comp] || 0) < minComponent) continue;
            const path = [];
            const tiles = new Map();
            for (let k = endKey; k !== undefined; k = prev.get(k)) {
                const [x, y] = parseKey(k);
                path.push([x, y]);
                if (interior.has(k)) continue;
                for (const [dx, dy] of [[0, 0], ...N4]) {
                    if (!has(x + dx, y + dy)) tiles.set(key(x + dx, y + dy), [x + dx, y + dy]);
                }
            }
            if (tiles.size === 0) continue;
            const sig = [...tiles.keys()].sort().join(';');
            if (seenSets.has(sig)) continue;
            seenSets.add(sig);
            const list = [...tiles.values()];
            const gain = model.gain(list);
            if (gain <= 0) continue;
            out.push({ component: comp, componentSize: sizes[comp] || 0, tiles: list, gain, path: path.reverse() });
        }
        out.sort((a, b) => (b.gain / b.tiles.length) - (a.gain / a.tiles.length) || b.gain - a.gain);
        return out.slice(0, limit);
    }

    /**
     * The "Grow yard" objective (#639): what to target among `candidateTiles`
     * (reachable, uncollected tiles) and what it's worth.
     * Returns {targetTiles: [{x, y, gain}], bridges, value} — value is the
     * yard growth if every target tile and bridge were collected.
     */
    function yardObjective(model, candidateTiles, opts = {}) {
        const targetTiles = yardTileGains(model, candidateTiles, opts);
        const bridges = opts.range ? findBridges(model, opts) : [];
        const all = targetTiles.map(t => [t.x, t.y]);
        for (const b of bridges) all.push(...b.tiles);
        return { targetTiles, bridges, value: model.gain(all) };
    }

    // ── Übersquadrat ─────────────────────────────────────────────

    /**
     * Every side×side square inside `range` ({minX, maxX, minY, maxY},
     * inclusive) missing at least one and at most `maxMissing` collected
     * tiles: a 2-D prefix sum over the range. Fewest missing first, ties by
     * distance from `centre` ({x, y} in tile space; the range centre by
     * default). Mirrors square_candidates() in src/coverage_tracker.py.
     * Returns [{side, x, y, missing: [[x, y]], missing_count}].
     */
    function enumerateSquares(visited, side, range, { maxMissing = Infinity, limit = 40, centre = null } = {}) {
        const has = toHas(visited);
        const w = range.maxX - range.minX + 1, h = range.maxY - range.minY + 1;
        if (side < 1 || side > w || side > h) return [];
        const P = new Int32Array((w + 1) * (h + 1));
        for (let r = 0; r < h; r++) {
            let rowSum = 0;
            for (let c = 0; c < w; c++) {
                rowSum += has(range.minX + c, range.minY + r) ? 1 : 0;
                P[(r + 1) * (w + 1) + c + 1] = P[r * (w + 1) + c + 1] + rowSum;
            }
        }
        const cx = centre ? centre.x : (range.minX + range.maxX + 1) / 2;
        const cy = centre ? centre.y : (range.minY + range.maxY + 1) / 2;
        const found = [];
        for (let r = 0; r + side <= h; r++) {
            for (let c = 0; c + side <= w; c++) {
                const count = P[(r + side) * (w + 1) + c + side] - P[r * (w + 1) + c + side] -
                    P[(r + side) * (w + 1) + c] + P[r * (w + 1) + c];
                const missing = side * side - count;
                if (missing > 0 && missing <= maxMissing) {
                    const x = range.minX + c, y = range.minY + r;
                    found.push({ x, y, missing, d: Math.hypot(x + side / 2 - cx, y + side / 2 - cy) });
                }
            }
        }
        found.sort((a, b) => a.missing - b.missing || a.d - b.d);
        return found.slice(0, limit).map(({ x, y }) => {
            const holes = [];
            for (let yy = y; yy < y + side; yy++) {
                for (let xx = x; xx < x + side; xx++) if (!has(xx, yy)) holes.push([xx, yy]);
            }
            return { side, x, y, missing: holes, missing_count: holes.length };
        });
    }

    // Straight-line km to road km, as the worker's ROAD_DETOUR_FACTOR.
    const ROAD_FACTOR = 1.3;

    /** Nearest-neighbour closed tour start -> points -> end (or back to
     *  start), in straight-line km: a rough cost to collect the points. */
    function roughTourKm(start, points, end = null) {
        const left = points.slice();
        let at = start, km = 0;
        while (left.length) {
            let bi = 0, bd = Infinity;
            for (let i = 0; i < left.length; i++) {
                const d = haversineKm(at, left[i]);
                if (d < bd) { bd = d; bi = i; }
            }
            km += bd;
            at = left.splice(bi, 1)[0];
        }
        return km + haversineKm(at, end || start);
    }

    /**
     * Rank next-size squares (#638) from enumerateSquares or the
     * /ubersquadrat-candidates endpoint for a ride from `start`.
     *
     * A square is dropped when any missing tile is uncollected water (it can
     * never be completed), lies outside `inRange(x, y)` (the area whose
     * water is known) or outside the drawn area (`inArea(lat, lon)`). The
     * rest are ranked by cost: a rough road-km tour through the missing
     * tiles plus a tile-width per missing tile (each has to be ridden into),
     * so fewer missing tiles and a tighter, nearer cluster both rank higher.
     *
     * Returns {ranked: [{side, x, y, missing, missingCount, containsCurrent,
     * estKm, cost, lookahead}], dropped: {water, range, area}}.
     */
    function rankSquareCandidates(candidates, { zoom, start, end = null, isRoadless = NEVER, inRange = null, inArea = null, n = null } = {}) {
        const dropped = { water: 0, range: 0, area: 0 };
        const ranked = [];
        const seen = new Set();
        for (const c of candidates || []) {
            const id = `${c.side}:${c.x},${c.y}`;
            if (seen.has(id)) continue;
            seen.add(id);
            const missing = (c.missing || []).map(xyOf);
            if (missing.some(([x, y]) => isRoadless(x, y))) { dropped.water++; continue; }
            if (inRange && missing.some(([x, y]) => !inRange(x, y))) { dropped.range++; continue; }
            const centres = missing.map(([x, y]) => tileCentre(x, y, zoom));
            if (inArea && centres.some(p => !inArea(p.lat, p.lon))) { dropped.area++; continue; }
            const estKm = start ? roughTourKm(start, centres, end) * ROAD_FACTOR : 0;
            const side = tileSideKm(zoom, centres.length ? centres[0].lat : (start ? start.lat : 0));
            ranked.push({
                side: c.side, x: c.x, y: c.y,
                missing, missingCount: missing.length,
                containsCurrent: !!c.contains_current,
                lookahead: n != null && c.side > n + 1,
                estKm,
                cost: estKm + missing.length * side,
            });
        }
        ranked.sort((a, b) => a.cost - b.cost || a.missingCount - b.missingCount);
        return { ranked, dropped };
    }

    /**
     * The "Grow übersquadrat" objective (#638): the chosen square's missing
     * tiles are a mandatory target set. `choice` indexes the ranked list
     * (the rider can cycle through candidates). Returns {targetTiles,
     * value: side, candidate, ranked, dropped} or targetTiles [] when
     * nothing qualifies.
     */
    function ubersquadratObjective(candidates, opts = {}) {
        const { ranked, dropped } = rankSquareCandidates(candidates, opts);
        const i = Math.min(Math.max(opts.choice || 0, 0), Math.max(ranked.length - 1, 0));
        const candidate = ranked[i] || null;
        return {
            targetTiles: candidate ? candidate.missing : [],
            value: candidate ? candidate.side : 0,
            candidate, ranked, dropped,
        };
    }

    const api = {
        key, parseKey, toHas, tileCentre, tileSideKm, haversineKm,
        yardInputsFromVisited, yardInputsFromServer, createYardModel, yardTileGains, findBridges, yardObjective,
        enumerateSquares, roughTourKm, rankSquareCandidates, ubersquadratObjective,
    };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.ExploreObjectives = api;
})(typeof self !== 'undefined' ? self : this);
