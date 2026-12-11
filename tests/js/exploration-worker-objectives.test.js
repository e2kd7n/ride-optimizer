// Worker tests for the grow modes: "Grow Ã¼bersquadrat" (#638, mandatory
// target set) and "Grow yard" (#639, marginal-gain targets and bridges).
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const Objectives = require('../../static/js/explore-objectives.js');
const { findYard, tileBounds } = require('../../static/js/explore-refine.js');

function loadWorker() {
    const src = fs.readFileSync(path.join(__dirname, '..', '..', 'static', 'js', 'exploration-worker.js'), 'utf8');
    const posted = [];
    const ctx = {
        self: { postMessage: (m) => posted.push(m), ExploreObjectives: Objectives },
        Math, Map, Set, Object, Array, Number, Error,
    };
    vm.createContext(ctx);
    vm.runInContext(src + '\n;this.__w = { onmessage: self.onmessage, cornerStops, constructMandatoryTour };', ctx);
    return { ...ctx.__w, posted };
}

const ZOOM = 17;
const X0 = 33600, Y0 = 48700;   // start tile (around 41.9 N, 87.7 W)
const centreOf = (x, y) => { const b = tileBounds(x, y, ZOOM); return { lat: (b[0] + b[2]) / 2, lon: (b[1] + b[3]) / 2 }; };
const start = centreOf(X0, Y0);

/** Coverage over tiles x0..x1, y0..y1 with `visited` keys. */
function coverage(visited, x0, y0, x1, y1, roadlessRuns = []) {
    const nw = tileBounds(x0, y0, ZOOM), se = tileBounds(x1, y1, ZOOM);
    const v = {};
    for (const k of visited) v[k] = {};
    return { zoom: ZOOM, visited: v, bounds: [se[0] + 1e-7, nw[1] + 1e-7, nw[2] - 1e-7, se[3] - 1e-7], roadless_runs: roadlessRuns };
}

function block(x0, y0, w, h, into = new Set()) {
    for (let x = x0; x < x0 + w; x++) for (let y = y0; y < y0 + h; y++) into.add(`${x},${y}`);
    return into;
}

function run(w, msg) {
    w.posted.length = 0;
    w.onmessage({ data: { runId: 1, start, end: null, routeType: 'round_trip', shape: 'loop', mode: 'tiles', ...msg } });
    return {
        routes: w.posted.filter(m => m.type === 'route').map(m => m.route),
        done: w.posted.find(m => m.type === 'done'),
        error: w.posted.find(m => m.type === 'error'),
    };
}

// A 12x12 square east of the start with an L of 23 tiles missing: the
// 12x12 at (X0+2, Y0-6) minus its last row and column.
const SQ = { side: 12, x: X0 + 2, y: Y0 - 6 };
const ridden = block(SQ.x, SQ.y, 11, 11);
const missing = [];
for (let i = 0; i < 12; i++) missing.push([SQ.x + 11, SQ.y + i]);
for (let i = 0; i < 11; i++) missing.push([SQ.x + i, SQ.y + 11]);

test('mandatory set: every missing tile is routed when the distance allows', () => {
    const w = loadWorker();
    const { routes, done, error } = run(w, {
        distanceKm: 30,
        optimizeFor: 'grow_ubersquadrat',
        coverageData: coverage(ridden, X0 - 30, Y0 - 30, X0 + 30, Y0 + 30),
        objective: { kind: 'ubersquadrat', zoom: ZOOM, ...SQ, missing },
    });
    assert.equal(error, undefined);
    assert.equal(done.totalRoutes, 1);
    assert.equal(routes.length, 1);
    const r = routes[0];
    assert.equal(r.objective.kind, 'ubersquadrat');
    assert.equal(r.objective.complete, true);
    assert.equal(r.objective.total, 23);
    assert.equal(r.objective.planned, 23);
    const claimed = new Set(r.newTilesByZoom[0].tiles.map(t => `${t.x},${t.y}`));
    for (const [x, y] of missing) assert.ok(claimed.has(`${x},${y}`), `${x},${y} targeted`);
    assert.ok(r.waypoints.every(wp => wp.mandatory === true));
    // Corner stops: a waypoint claims up to 4 tiles, so fewer stops than tiles.
    assert.ok(r.waypoints.length < 23);
});

test('mandatory set: a short ride covers part of it and says how much', () => {
    const w = loadWorker();
    const { routes } = run(w, {
        distanceKm: 5,
        optimizeFor: 'grow_ubersquadrat',
        coverageData: coverage(ridden, X0 - 30, Y0 - 30, X0 + 30, Y0 + 30),
        objective: { kind: 'ubersquadrat', zoom: ZOOM, ...SQ, missing },
    });
    assert.equal(routes.length, 1);
    const o = routes[0].objective;
    assert.equal(o.complete, false);
    assert.ok(o.planned > 0 && o.planned < o.total, `planned ${o.planned} of ${o.total}`);
});

test('mandatory set: a square with open water is refused', () => {
    const w = loadWorker();
    const [wx, wy] = missing[5];
    const { routes, error } = run(w, {
        distanceKm: 30,
        optimizeFor: 'grow_ubersquadrat',
        coverageData: coverage(ridden, X0 - 30, Y0 - 30, X0 + 30, Y0 + 30, [[wy, wx, wx]]),
        objective: { kind: 'ubersquadrat', zoom: ZOOM, ...SQ, missing },
    });
    assert.equal(routes.length, 0);
    assert.match(error.message, /open-water/);
});

test('cornerStops groups tiles that share a corner', () => {
    const w = loadWorker();
    const tiles = [[0, 0], [1, 0], [0, 1], [1, 1], [5, 5]].map(([dx, dy]) => {
        const x = X0 + dx, y = Y0 + dy, c = centreOf(x, y);
        return { key: `${x},${y}`, x, y, lat: c.lat, lon: c.lon };
    });
    const stops = w.cornerStops(tiles, ZOOM, start);
    assert.equal(stops.length, 2);
    assert.equal(stops[0].tiles.length, 4);
});

// Yard: a 15x15 ridden block around the start (yard 13x13 = 169) with a
// 7x7 cluster (yard-sized 25) two tiles east, behind a one-tile gap.
function yardScenario() {
    const visited = block(X0 - 7, Y0 - 7, 15, 15);
    block(X0 + 9, Y0 - 3, 7, 7, visited);
    const inputs = Objectives.yardInputsFromVisited(visited);
    const runs = [];
    for (const [k, id] of inputs.interior) {
        const [x, y] = Objectives.parseKey(k);
        runs.push([y, x, x, id]);
    }
    const components = {
        interior_runs: runs, components: inputs.sizes,
        yard_component: inputs.yardComponent, yard_size: inputs.yardSize,
    };
    return { visited, components };
}

test('grow yard: each route\'s predicted yard delta matches a recompute from its tiles', () => {
    const w = loadWorker();
    const { visited, components } = yardScenario();
    const { routes, error } = run(w, {
        distanceKm: 20,
        optimizeFor: 'grow_yard',
        coverageData: coverage(visited, X0 - 40, Y0 - 40, X0 + 40, Y0 + 40),
        objective: { kind: 'yard', zoom: ZOOM, components },
    });
    assert.equal(error, undefined);
    assert.ok(routes.length > 0);
    const asObj = (set) => Object.fromEntries([...set].map(k => [k, 1]));
    const before = findYard(asObj(visited)).size;
    let bestGain = 0;
    for (const r of routes) {
        assert.equal(r.objective.kind, 'yard');
        assert.equal(r.objective.before, before);
        const after = new Set(visited);
        for (const t of r.newTilesByZoom[0].tiles) after.add(`${t.x},${t.y}`);
        assert.equal(r.objective.after, findYard(asObj(after)).size, r.direction);
        bestGain = Math.max(bestGain, r.objective.after - r.objective.before);
    }
    assert.ok(bestGain > 0);
    // The east route bridges to the 7x7 cluster: far more than its own tiles.
    const east = routes.find(r => r.objective.bridges > 0);
    assert.ok(east, 'some route takes the bridge');
    assert.ok(east.objective.after - east.objective.before >= 25);
});

test('grow yard without its module loaded reports an error', () => {
    const { components, visited } = yardScenario();
    const src = fs.readFileSync(path.join(__dirname, '..', '..', 'static', 'js', 'exploration-worker.js'), 'utf8');
    const posted = [];
    const ctx = { self: { postMessage: (m) => posted.push(m) }, Math, Map, Set, Object, Array, Number, Error };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    ctx.self.onmessage({ data: { runId: 2, start, distanceKm: 20, routeType: 'round_trip', optimizeFor: 'grow_yard',
        coverageData: coverage(visited, X0 - 40, Y0 - 40, X0 + 40, Y0 + 40),
        objective: { kind: 'yard', zoom: ZOOM, components } } });
    const err = posted.find(m => m.type === 'error');
    assert.ok(err);
    assert.match(err.message, /unavailable/);
});
