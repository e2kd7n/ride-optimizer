// Pure parts of scripts/explore_benchmark/ (#644): metrics, the independent
// cluster-rule check, tables, the route-call pacer and argument parsing.
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const ROOT = path.join(__dirname, '..', '..');
const R = require(path.join(ROOT, 'static', 'js', 'explore-refine.js'));
const M = require(path.join(ROOT, 'scripts', 'explore_benchmark', 'lib', 'metrics.js'));
const T = require(path.join(ROOT, 'scripts', 'explore_benchmark', 'lib', 'table.js'));
const { makePacer } = require(path.join(ROOT, 'scripts', 'explore_benchmark', 'lib', 'app.js'));
const { parseArgs } = require(path.join(ROOT, 'scripts', 'explore_benchmark', 'run.js'));
const SCENARIOS = require(path.join(ROOT, 'scripts', 'explore_benchmark', 'scenarios.js'));

const LAT0 = 41.99, LON0 = -87.70;
const KM_LAT = 1 / 111.32, KM_LON = 1 / (111.32 * Math.cos(LAT0 * Math.PI / 180));
const pt = (e, n) => [LAT0 + n * KM_LAT, LON0 + e * KM_LON];
function line(...corners) {
    const out = [];
    for (let c = 1; c < corners.length; c++) {
        const a = corners[c - 1], b = corners[c];
        const n = Math.max(1, Math.round(Math.hypot(b[0] - a[0], b[1] - a[1]) / 0.01));
        for (let i = c === 1 ? 0 : 1; i <= n; i++) out.push(pt(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n));
    }
    return out;
}
const Z = 17;

/** z17 grid around the origin, all visited except `holes` ([x, y]). */
function grid(holes = []) {
    const visited = new Set();
    const a = R.latLonToTile(...pt(-3, 3), Z), b = R.latLonToTile(...pt(6, -3), Z);
    for (let x = a.x; x <= b.x; x++) for (let y = a.y; y <= b.y; y++) visited.add(`${x},${y}`);
    for (const [x, y] of holes) visited.delete(`${x},${y}`);
    return { zoom: Z, visited, isRoadless: () => false };
}

test('turnStats: straight line has no turns; a right angle is one turn; a hairpin is a U-turn', () => {
    assert.deepEqual(M.turnStats(line([0, 0], [3, 0])), { turns: 0, uturns: 0 });
    assert.deepEqual(M.turnStats(line([0, 0], [1.5, 0], [1.5, 1.5])), { turns: 1, uturns: 0 });
    assert.deepEqual(M.turnStats(line([0, 0], [1.5, 0], [1.5, 0.02], [0, 0.02])), { turns: 1, uturns: 1 });
    assert.deepEqual(M.turnStats([]), { turns: 0, uturns: 0 });
});

test('clusterTilesLeft: a two-tile hole beside the route is left; a lone tile is not a cluster', () => {
    const route = line([0, 0], [2, 0]);
    const crossed = R.tilesTouched(route, Z);
    // A mid-route column; adjY is the row just north of the route there.
    const cx = Number([...crossed][Math.floor(crossed.size / 2)].split(',')[0]);
    const adjY = Math.min(...[...crossed].map(k => k.split(',').map(Number)).filter(([x]) => x === cx).map(([, y]) => y)) - 1;
    // That tile plus its northern neighbour: a cluster touching the route.
    const g2 = grid([[cx, adjY], [cx, adjY - 1]]);
    assert.deepEqual(M.clusterTilesLeft(route, g2, null, R), [`${cx},${adjY}`]);
    // Lone hole: not a cluster, nothing left.
    assert.deepEqual(M.clusterTilesLeft(route, grid([[cx, adjY]]), null, R), []);
    // A cluster one row further out doesn't touch the route.
    assert.deepEqual(M.clusterTilesLeft(route, grid([[cx, adjY - 1], [cx, adjY - 2]]), null, R), []);
    // Water and the horizon exempt a tile.
    const wet = { ...g2, isRoadless: (x, y) => x === cx && y === adjY };
    assert.deepEqual(M.clusterTilesLeft(route, wet, null, R), []);
    const farHorizon = [LAT0 - 0.5, LON0 + 0.5, LAT0 - 0.4, LON0 + 0.6];
    assert.deepEqual(M.clusterTilesLeft(route, g2, farHorizon, R), []);
});

test('spurSummary keeps outermost spurs and counts the wasted ones', () => {
    const spurs = [
        { fromKm: 1, toKm: 2, exclusiveTiles: 0 },
        { fromKm: 1.2, toKm: 1.8, exclusiveTiles: 3 },   // inside the first
        { fromKm: 5, toKm: 5.5, exclusiveTiles: 2 },
    ];
    const s = M.spurSummary(spurs);
    assert.equal(s.spurs, 2);
    assert.equal(s.wastedSpurs, 1);
    assert.equal(s.wastedKm, 1);
});

test('measure reports every column the table shows', () => {
    const coords = line([0, 0], [2, 0], [2, 1]);
    const m = M.measure({ coords, km: 3, ms: 2000, calls: 4, stats: { sweepUnreachable: 1, sweepOverBudget: true, budgetLimited: false } },
        grid(), null, R);
    for (const [, key] of T.COLUMNS) assert.ok(key in m, `missing ${key}`);
    assert.equal(m.newTiles, 0);
    assert.equal(m.sweepCapped, true);
    assert.equal(m.callBudgetHit, false);
    assert.equal(m.walkM, null);
    assert.equal(m.seconds, 2);
});

test('resultsTable aligns columns and flags failures', () => {
    const out = T.resultsTable({
        a: { km: 10, newTiles: 5, tilesPerKm: 0.5, turns: 3, uturns: 0, clusterTilesLeft: 1, calls: 4, seconds: 1, failures: 1, direction: 'N' },
        b: { error: 'no route' },
    });
    const lines = out.split('\n');
    assert.equal(lines.length, 4);
    assert.match(lines[2], /^a\s+10\.0\s+5\s+0\.50/);
    assert.match(lines[2], /! 1 route call\(s\) failed \[N\]/);
    assert.match(lines[3], /^b\s+-/);
    assert.match(lines[3], /! no route/);
});

test('compareTable: delta rows use shown values and mark better/worse', () => {
    const before = { s: { km: 80.04, newTiles: 100, turns: 200, uturns: 10, wastedKm: 0.71 } };
    const after = { s: { km: 78.0, newTiles: 101, turns: 210, uturns: 10, wastedKm: 0.74 } };
    const out = T.compareTable(before, after, ['old', 'new']).split('\n');
    // Cells are right-aligned under their header.
    const col = (h) => out[4].slice(0, out[0].indexOf(h) + h.length).split(/\s{2,}/).pop();
    assert.equal(col('km'), '-2.0');
    assert.equal(col('tiles'), '+1 ✓');
    assert.equal(col('turns'), '+10 ✗');
    assert.equal(col('U'), '=');
    assert.equal(col('w.km'), '=');   // 0.7 -> 0.7 once rounded
    // A scenario on one side only.
    assert.match(T.compareTable({}, after), /\(not run\)/);
});

test('makePacer never lets more than `limit` calls into a window', async () => {
    let t = 0;
    const waits = [];
    const pace = makePacer(3, 60000, () => t, async (ms) => { waits.push(ms); t += ms; });
    for (let i = 0; i < 7; i++) await pace();
    assert.equal(waits.length, 2);      // calls 4 and 7 had to wait
    assert.ok(t >= 120000);
});

test('parseArgs', () => {
    const o = parseArgs(['--scenario', 'a,b', '--before-ref', 'origin/main', '--refine-opts', '{"callBudget":99}', '--diff', 'x', 'y']);
    assert.deepEqual(o.scenarios, ['a', 'b']);
    assert.equal(o.beforeRef, 'origin/main');
    assert.deepEqual(o.refineOpts, { callBudget: 99 });
    assert.deepEqual(o.diff, ['x', 'y']);
    assert.throws(() => parseArgs(['--bogus']), /unknown option/);
    assert.throws(() => parseArgs(['--code']), /needs a value/);
});

test('built-in scenarios are well formed and keep start points coarse', () => {
    const names = Object.keys(SCENARIOS);
    assert.ok(names.length >= 4 && names.length <= 6);
    for (const [name, sc] of Object.entries(SCENARIOS)) {
        assert.ok(sc.area || sc.view, `${name}: needs area or view`);
        assert.ok(sc.km > 0, name);
        const box = sc.area || sc.view;
        assert.ok(box[2] - box[0] <= 0.44 && box[3] - box[1] <= 0.44, `${name}: horizon too big for the coverage endpoint`);
        // Privacy (CLAUDE.md): no precise points — two decimals at most.
        for (const p of [sc.start, sc.end].filter(Boolean)) {
            for (const v of [p.lat, p.lon]) assert.equal(Number(v.toFixed(2)), v, `${name}: ${v} is more precise than ~1 km`);
        }
    }
});
