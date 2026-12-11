// Unit tests for static/js/explore-objectives.js: the planner-agnostic yard
// (#639) and übersquadrat (#638) objective functions.
const test = require('node:test');
const assert = require('node:assert/strict');
const O = require('../../static/js/explore-objectives.js');
const { findYard } = require('../../static/js/explore-refine.js');

/** Seeded PRNG (mulberry32), so a failing grid can be reproduced. */
function rng(seed) {
    let a = seed >>> 0;
    return () => {
        a = (a + 0x6D2B79F5) >>> 0;
        let t = a;
        t = Math.imul(t ^ (t >>> 15), t | 1);
        t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
}

function block(x0, y0, w, h, into = new Set()) {
    for (let x = x0; x < x0 + w; x++) for (let y = y0; y < y0 + h; y++) into.add(`${x},${y}`);
    return into;
}

const asObj = (set) => Object.fromEntries([...set].map(k => [k, 1]));
const yardSize = (set) => findYard(asObj(set)).size;
const withTiles = (set, tiles) => { const s = new Set(set); for (const [x, y] of tiles) s.add(`${x},${y}`); return s; };

function randomGrid(rand, size, density) {
    const s = new Set();
    for (let x = 0; x < size; x++) for (let y = 0; y < size; y++) if (rand() < density) s.add(`${x},${y}`);
    return s;
}

function modelFor(visited, isRoadless) {
    return O.createYardModel({ has: visited, isRoadless, inputs: O.yardInputsFromVisited(visited) });
}

// ── Yard: marginal gain (#639 acceptance: property test) ─────────────

test('per-tile marginal yard gain equals a full recompute on random grids', () => {
    let checked = 0;
    for (let seed = 1; seed <= 60; seed++) {
        const rand = rng(seed);
        const visited = randomGrid(rand, 12, 0.55 + rand() * 0.35);
        const model = modelFor(visited);
        const before = yardSize(visited);
        assert.equal(model.baseYard(), before, `seed ${seed}: base yard`);
        for (let x = -1; x <= 12; x++) {
            for (let y = -1; y <= 12; y++) {
                if (visited.has(`${x},${y}`)) continue;
                const expected = yardSize(withTiles(visited, [[x, y]])) - before;
                assert.equal(model.gain([[x, y]]), expected, `seed ${seed}, tile ${x},${y}`);
                checked++;
            }
        }
    }
    assert.ok(checked > 500);
});

test('multi-tile gains and greedy commits match full recomputes', () => {
    for (let seed = 200; seed < 260; seed++) {
        const rand = rng(seed);
        const visited = randomGrid(rand, 14, 0.6 + rand() * 0.3);
        const model = modelFor(visited);
        let current = new Set(visited);
        for (let round = 0; round < 4; round++) {
            const tiles = [];
            const k = 1 + Math.floor(rand() * 6);
            for (let i = 0; i < k; i++) tiles.push([Math.floor(rand() * 14), Math.floor(rand() * 14)]);
            const expected = yardSize(withTiles(current, tiles)) - yardSize(current);
            assert.equal(model.gain(tiles), expected, `seed ${seed} round ${round}`);
            model.commit(tiles);
            current = withTiles(current, tiles);
            assert.equal(model.yardSize(), yardSize(current), `seed ${seed} round ${round}: committed`);
        }
        model.reset();
        assert.equal(model.yardSize(), yardSize(visited));
    }
});

test('server-style windowed inputs give exact gains inside the window', () => {
    // Window-clipped interior labels + full-history component sizes (what
    // /api/exploration/yard-components returns) must score like the full set.
    for (let seed = 300; seed < 340; seed++) {
        const rand = rng(seed);
        const visited = randomGrid(rand, 20, 0.7 + rand() * 0.25);
        const full = O.yardInputsFromVisited(visited);
        const win = { minX: 5, maxX: 14, minY: 5, maxY: 14 };
        const runs = [];
        for (const [k, id] of full.interior) {
            const [x, y] = O.parseKey(k);
            if (x >= win.minX && x <= win.maxX && y >= win.minY && y <= win.maxY) runs.push([y, x, x, id]);
        }
        const server = O.yardInputsFromServer({
            interior_runs: runs, components: full.sizes,
            yard_component: full.yardComponent, yard_size: full.yardSize,
        });
        const model = O.createYardModel({ has: visited, inputs: server });
        const reference = O.createYardModel({ has: visited, inputs: full });
        for (let x = win.minX + 2; x <= win.maxX - 2; x++) {
            for (let y = win.minY + 2; y <= win.maxY - 2; y++) {
                assert.equal(model.gain([[x, y]]), reference.gain([[x, y]]), `seed ${seed}, ${x},${y}`);
            }
        }
    }
});

test('water is never collected, so it never counts as yard gain', () => {
    // 5x5 block with (2,2) unridden and (2,1) open water.
    const visited = block(0, 0, 5, 5);
    visited.delete('2,2');
    visited.delete('2,1');
    const isRoadless = (x, y) => x === 2 && y === 1;
    const model = modelFor(visited, isRoadless);
    // (2,2) borders the water, so it can never be interior itself; only
    // (2,3), which it completes, counts.
    const expected = yardSize(withTiles(visited, [[2, 2]])) - yardSize(visited);
    assert.equal(model.gain([[2, 2]]), expected);
    // Asking for the water tile too changes nothing.
    assert.equal(model.gain([[2, 1], [2, 2]]), expected);
    assert.equal(model.gain([[2, 1]]), 0);
    // Without the water rule, (2,1) + (2,2) would fill the block.
    assert.ok(modelFor(visited).gain([[2, 1], [2, 2]]) > expected);
    const gains = O.yardTileGains(model, [[2, 1], [2, 2]]);
    assert.deepEqual(gains.map(g => [g.x, g.y]), [[2, 2]]);
});

// ── Yard: bridges ────────────────────────────────────────────────────

test('a bridge finds the cheapest join to a nearby component and its merged size', () => {
    // 7x7 yard (25 interior) and a 5x5 cluster (9 interior) with a one-tile
    // gap column at x = 7.
    const visited = block(0, 0, 7, 7);
    block(8, 1, 5, 5, visited);
    const model = modelFor(visited);
    assert.equal(model.baseYard(), 25);
    const bridges = O.findBridges(model, { range: { minX: -2, maxX: 15, minY: -2, maxY: 9 } });
    assert.equal(bridges.length, 1);
    const b = bridges[0];
    assert.equal(b.componentSize, 9);
    // Three gap tiles in a column make one row of the gap interior.
    assert.equal(b.tiles.length, 3);
    assert.ok(b.tiles.every(([x]) => x === 7));
    const after = yardSize(withTiles(visited, b.tiles));
    assert.equal(b.gain, after - 25);
    assert.ok(25 + b.gain >= 25 + 9, 'the cluster merges into the yard');
});

test('bridges avoid water and respect canCollect', () => {
    const visited = block(0, 0, 7, 7);
    block(8, 1, 5, 5, visited);
    const range = { minX: -2, maxX: 15, minY: -2, maxY: 9 };
    const water = (x) => x === 7;
    const blocked = O.findBridges(modelFor(visited, water), { range });
    assert.equal(blocked.length, 0, 'the only join crosses water');
    const fenced = O.findBridges(modelFor(visited), { range, canCollect: (x, y) => y > 3 });
    assert.equal(fenced.length, 1);
    assert.ok(fenced[0].tiles.every(([, y]) => y > 3));
});

test('yardObjective totals tile and bridge gains', () => {
    const visited = block(0, 0, 7, 7);
    block(8, 1, 5, 5, visited);
    const model = modelFor(visited);
    const candidates = [];
    for (let x = -1; x <= 13; x++) for (let y = -1; y <= 7; y++) if (!visited.has(`${x},${y}`)) candidates.push([x, y]);
    const res = O.yardObjective(model, candidates, { range: { minX: -2, maxX: 15, minY: -2, maxY: 9 } });
    assert.ok(res.targetTiles.length > 0);
    assert.ok(res.targetTiles.every(t => t.gain > 0));
    assert.equal(res.bridges.length, 1);
    assert.ok(res.value >= res.bridges[0].gain);
});

// ── Übersquadrat: candidate enumeration and ranking (#638) ──────────

test('enumerateSquares matches a brute-force scan', () => {
    for (let seed = 1; seed <= 40; seed++) {
        const rand = rng(seed);
        const visited = randomGrid(rand, 12, 0.5 + rand() * 0.45);
        const side = 1 + Math.floor(rand() * 5);
        const maxMissing = 1 + Math.floor(rand() * 8);
        const range = { minX: 0, maxX: 11, minY: 0, maxY: 11 };
        const got = new Map(O.enumerateSquares(visited, side, range, { maxMissing, limit: 1e9 })
            .map(c => [`${c.x},${c.y}`, c.missing.map(t => t.join(',')).sort().join(';')]));
        const want = new Map();
        for (let x = 0; x + side <= 12; x++) {
            for (let y = 0; y + side <= 12; y++) {
                const holes = [];
                for (let a = x; a < x + side; a++) for (let b = y; b < y + side; b++) if (!visited.has(`${a},${b}`)) holes.push(`${a},${b}`);
                if (holes.length > 0 && holes.length <= maxMissing) want.set(`${x},${y}`, holes.sort().join(';'));
            }
        }
        assert.deepEqual(got, want, `seed ${seed}`);
    }
});

test('growing the current square lists the four containing squares', () => {
    const visited = block(10, 10, 5, 5);
    const cands = O.enumerateSquares(visited, 6, { minX: 5, maxX: 20, minY: 5, maxY: 20 }, { maxMissing: 11 });
    assert.deepEqual(cands.map(c => `${c.x},${c.y}`).sort(), ['10,10', '10,9', '9,10', '9,9']);
    assert.ok(cands.every(c => c.missing_count === 11));
});

const ZOOM = 17;
const START_TILE = { x: 33600, y: 48700 };
const startAt = O.tileCentre(START_TILE.x, START_TILE.y, ZOOM);

test('a square with an open-water tile is dropped, never just ranked lower', () => {
    const near = { side: 6, x: START_TILE.x, y: START_TILE.y, missing: [[START_TILE.x, START_TILE.y], [START_TILE.x + 1, START_TILE.y]] };
    const far = { side: 6, x: START_TILE.x + 30, y: START_TILE.y, missing: [[START_TILE.x + 30, START_TILE.y]] };
    const water = (x, y) => x === START_TILE.x + 1 && y === START_TILE.y;
    const { ranked, dropped } = O.rankSquareCandidates([near, far], { zoom: ZOOM, start: startAt, isRoadless: water });
    assert.deepEqual(ranked.map(c => c.x), [far.x]);
    assert.equal(dropped.water, 1);
});

test('candidates rank by missing count and distance, and respect area and range', () => {
    const base = { side: 6, y: START_TILE.y };
    const fewNear = { ...base, x: START_TILE.x, missing: [[START_TILE.x, START_TILE.y]] };
    const manyNear = { ...base, x: START_TILE.x + 1, missing: [[START_TILE.x + 1, START_TILE.y], [START_TILE.x + 2, START_TILE.y], [START_TILE.x + 3, START_TILE.y]] };
    const fewFar = { ...base, x: START_TILE.x + 60, missing: [[START_TILE.x + 60, START_TILE.y]] };
    const { ranked } = O.rankSquareCandidates([fewFar, manyNear, fewNear], { zoom: ZOOM, start: startAt });
    assert.deepEqual(ranked.map(c => c.x), [fewNear.x, manyNear.x, fewFar.x]);
    assert.ok(ranked[2].estKm > ranked[0].estKm);

    const inRange = (x) => x < START_TILE.x + 50;
    const r2 = O.rankSquareCandidates([fewFar, fewNear], { zoom: ZOOM, start: startAt, inRange });
    assert.deepEqual(r2.ranked.map(c => c.x), [fewNear.x]);
    assert.equal(r2.dropped.range, 1);

    const farCentre = O.tileCentre(START_TILE.x + 60, START_TILE.y, ZOOM);
    const inArea = (lat, lon) => Math.abs(lon - farCentre.lon) < 0.01;
    const r3 = O.rankSquareCandidates([fewFar, fewNear], { zoom: ZOOM, start: startAt, inArea });
    assert.deepEqual(r3.ranked.map(c => c.x), [fewFar.x]);
    assert.equal(r3.dropped.area, 1);
});

test('ubersquadratObjective returns the chosen candidate\'s missing tiles as targets', () => {
    const a = { side: 6, x: START_TILE.x, y: START_TILE.y, missing: [[START_TILE.x, START_TILE.y]], contains_current: true };
    const b = { side: 7, x: START_TILE.x + 10, y: START_TILE.y, missing: [[START_TILE.x + 10, START_TILE.y], [START_TILE.x + 11, START_TILE.y]] };
    const first = O.ubersquadratObjective([a, b], { zoom: ZOOM, start: startAt, n: 5 });
    assert.deepEqual(first.targetTiles, [[START_TILE.x, START_TILE.y]]);
    assert.equal(first.value, 6);
    assert.equal(first.candidate.containsCurrent, true);
    const second = O.ubersquadratObjective([a, b], { zoom: ZOOM, start: startAt, n: 5, choice: 1 });
    assert.equal(second.value, 7);
    assert.equal(second.candidate.lookahead, true);
    assert.equal(O.ubersquadratObjective([], { zoom: ZOOM }).targetTiles.length, 0);
});
