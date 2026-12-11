// "ors" planner: today's Explore pipeline, run from a code directory.
//
// Phase 1 is the Web Worker's optimize() (exploration-worker.js) and Phase 2
// is explore.js's refineRoute() with explore-refine.js, both loaded from
// `codeDir` into a Node vm with the DOM stubbed out. Road routing is the
// app's own POST /api/exploration/route (ORS behind it), so routes are real.
//
// Planner contract (shared by every planner in this folder):
//   createPlanner({ codeDir, app }) -> {
//     name, codeDir,
//     async plan(scenario, { coverage, refineOpts? }) -> {
//       coords: [[lat, lon], ...], km, direction?, walkM?, stats?, calls, failures, ms
//     }
//   }
// `scenario` is one entry of scenarios.js; `coverage` is the /exploration/tiles
// response with real roadless_runs merged in (a planner builds its own grid
// from it, as the UI does); refineOpts are extra options from the command
// line. A planner throws to report a failed plan.
'use strict';

const fs = require('fs'), path = require('path'), vm = require('vm');

const FILES = ['exploration-worker.js', 'explore.js', 'explore-refine.js'];

function createPlanner({ codeDir, app }) {
    codeDir = path.resolve(codeDir);
    for (const f of FILES) {
        if (!fs.existsSync(path.join(codeDir, f))) throw new Error(`${codeDir} has no ${f} (need ${FILES.join(', ')})`);
    }
    const src = Object.fromEntries(FILES.map(f => [f, fs.readFileSync(path.join(codeDir, f), 'utf8')]));
    // A fresh module instance per planner, so two code directories never share
    // require()'s cache entry by accident.
    const R = loadModule(path.join(codeDir, 'explore-refine.js'), src['explore-refine.js']);

    function phase1(scenario, coverage) {
        const posted = [];
        const wctx = { self: { postMessage: m => posted.push(m) }, Math, Map, Set, Object, Array, Number, Error };
        vm.createContext(wctx);
        vm.runInContext(src['exploration-worker.js'] + '\n;this.__opt = optimize;', wctx);
        const end = scenario.end || null;
        wctx.__opt({
            start: scenario.start, end, distanceKm: scenario.km, mode: 'tiles',
            routeType: end ? 'point_to_point' : 'round_trip', shape: end ? 'point_to_point' : (scenario.shape || 'loop'),
            ptpWild: !!end, coverageData: coverage, optimizeFor: scenario.optimizeFor || 'infill',
            areaBounds: scenario.area || null, windDirectionDeg: null, windSpeedKph: null,
        });
        const routes = posted.filter(m => m.type === 'route');
        const pick = scenario.direction
            ? routes.find(m => m.route.direction === scenario.direction)
            : routes.reduce((b, m) => (!b || m.route.stats.unvisited > b.route.stats.unvisited ? m : b), null);
        if (!pick) {
            const errs = posted.filter(m => m.type !== 'route').map(m => m.message || m.type).join('; ');
            throw new Error(`no Phase-1 route${scenario.direction ? ` for direction ${scenario.direction}` : ''}${errs ? ` (${errs})` : ''}`);
        }
        return pick;
    }

    async function phase2(scenario, pick, grid, refineOpts) {
        const stub = new Proxy(function () {}, {
            get: (t, k) => (k === Symbol.toPrimitive ? () => '' : stub), apply: () => stub, construct: () => stub,
        });
        const ctx = {
            window: { ExploreRefine: R, debounce: f => f }, document: { addEventListener() {}, getElementById: () => stub },
            L: stub, APIClient: function () { return app.routeClient; },
            Math, Map, Set, Object, Array, Number, Error, Promise, console,
        };
        vm.createContext(ctx);
        vm.runInContext(src['explore.js'] + '\n;this.__refine = refineRoute;', ctx);
        const start = scenario.start, fin = scenario.end || scenario.start;
        const base = [[start.lat, start.lon], ...pick.route.waypoints.map(w => [w.lat, w.lon]), [fin.lat, fin.lon]];
        const area = scenario.area || null;
        // As the UI does: fence the road route in the drawn area only when
        // the start and end are both inside it.
        const fence = area && R.pointInBounds(base[0], area) && R.pointInBounds(base[base.length - 1], area) ? area : null;
        return ctx.__refine(base, {
            targetKm: scenario.km, mode: scenario.end ? 'match' : 'cap', surfacePref: 'any',
            candidates: pick.candidates || [], dirBearing: 45, roadFilters: {},
            fenceBounds: fence, areaBounds: area,
            baseMeta: pick.route.waypoints.map(w => ({ tiles: typeof w.tiles === 'number' ? w.tiles : 1 })),
            grids: [grid], allowRetrace: scenario.shape === 'out_and_back',
            ...(scenario.refineOpts || {}), ...(refineOpts || {}),
        });
    }

    return {
        name: 'ors',
        codeDir,
        async plan(scenario, { coverage, refineOpts }) {
            const calls0 = app.counters.routeCalls, fail0 = app.counters.routeFailures;
            const t0 = Date.now();
            const pick = phase1(scenario, coverage);
            const out = await phase2(scenario, pick, R.makeGrid(coverage), refineOpts);
            if (!out || !out.route) throw new Error(`refineRoute failed: ${(out && out.message) || 'no route'}`);
            return {
                coords: out.route.coordinates,
                km: out.route.distance_km,
                direction: pick.route.direction,
                stats: out.stats,
                calls: app.counters.routeCalls - calls0,
                failures: app.counters.routeFailures - fail0,
                ms: Date.now() - t0,
            };
        },
    };
}

/** CommonJS-load `file` from its source without touching require's cache. */
function loadModule(file, source) {
    const module = { exports: {} };
    const fn = vm.runInThisContext(`(function (exports, require, module, __filename, __dirname) {${source}\n})`, { filename: file });
    fn(module.exports, require, module, file, path.dirname(file));
    return module.exports;
}

module.exports = { createPlanner };
