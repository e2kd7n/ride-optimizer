// Explore yard / übersquadrat client module (#637).
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const A = require(path.join(__dirname, '..', '..', 'static', 'js', 'explore-achievements.js'));

test('runsToKeys expands run-length rows', () => {
    assert.deepEqual([...A.runsToKeys([[5, 1, 3], [6, 2, 2]])].sort(),
        ['1,5', '2,5', '2,6', '3,5']);
    assert.equal(A.runsToKeys(null).size, 0);
    assert.equal(A.runsToKeys([]).size, 0);
});

test('squareLatLngBounds spans n tiles from the top-left tile', () => {
    // At zoom 1 the world is 2x2 tiles; the 1x1 square at (1, 0) is the NE quarter.
    const [[south, west], [north, east]] = A.squareLatLngBounds(1, 0, 1, 1);
    assert.equal(west, 0);
    assert.equal(east, 180);
    assert.ok(Math.abs(south) < 1e-9);
    assert.ok(north > 85 && north < 85.06);
    // The 2x2 square at (0, 0) is the whole world.
    const whole = A.squareLatLngBounds(0, 0, 2, 1);
    assert.equal(whole[0][1], -180);
    assert.equal(whole[1][1], 180);
});

test('formatStats names each zoom and counts tied positions', () => {
    assert.equal(A.formatStats({
        zoom: 14, yard: { size: 412 }, ubersquadrat: { n: 18, position_count: 3 },
    }), 'Yard 412 · Übersquadrat 18×18 (+2 other positions)');
    assert.equal(A.formatStats({
        zoom: 17, yard: { size: 2031 }, ubersquadrat: { n: 41, position_count: 1 },
    }), `Yardinho ${(2031).toLocaleString()} · Übersquadratinho 41×41`);
    assert.equal(A.formatStats({
        zoom: 14, yard: { size: 0 }, ubersquadrat: { n: 5, position_count: 2 },
    }), 'Yard 0 · Übersquadrat 5×5 (+1 other position)');
    assert.equal(A.formatStats(null), '');
});

test('sync fetches once per version and exposes yard + square', async () => {
    let calls = 0;
    const api = {
        getAchievements: async (zoom) => {
            calls++;
            return {
                status: 'success', zoom, achievements_version: 'v1',
                yard: { size: 2, runs: [[10, 4, 5]] },
                ubersquadrat: { n: 3, positions: [[100, 200]], position_count: 1 },
            };
        },
    };
    const coverage = { zoom: 14, achievements_version: 'v1' };
    assert.equal(await A.sync([coverage], api), true);
    assert.equal(await A.sync([coverage], api), false); // same version: no refetch
    assert.equal(calls, 1);
    // A cached corridor box naming an older version: fetched once, and the
    // newer answer doesn't make that old version refetch again.
    assert.equal(await A.sync([{ zoom: 14, achievements_version: 'v0' }], api), true);
    assert.equal(await A.sync([{ zoom: 14, achievements_version: 'v0' }], api), false);
    assert.equal(await A.sync([coverage], api), false);
    assert.equal(calls, 2);
    assert.deepEqual([...A.yardKeys(14)].sort(), ['4,10', '5,10']);
    assert.deepEqual(A.ubersquadratBounds(14), A.squareLatLngBounds(100, 200, 3, 14));

    A.setShow('yard', false);
    A.setShow('uber', false);
    assert.equal(A.yardKeys(14).size, 0);
    assert.equal(A.ubersquadratBounds(14), null);
    assert.match(A.signature([14]), /^14:v1\|00$/);
    A.setShow('yard', true);
    A.setShow('uber', true);
});

test('sync keeps the last good data when a fetch fails', async () => {
    const api = { getAchievements: async () => { throw new Error('offline'); } };
    assert.equal(await A.sync([{ zoom: 17, achievements_version: 'x' }], api), false);
    assert.equal(A.yardKeys(17).size, 0);
    assert.equal(A.ubersquadratBounds(17), null);
    // Coverage without a version (an older server) is ignored.
    assert.equal(await A.sync([{ zoom: 14 }], api), false);
});

test('formatDelta shows only what grows, per shown zoom (#640)', () => {
    const delta = {
        14: { yard: { before: 399, after: 456 }, ubersquadrat: { before: 18, after: 19 } },
        17: { yard: { before: 3555, after: 3555 }, ubersquadrat: { before: 18, after: 18 } },
    };
    const both = A.formatDelta(delta, [14, 17]);
    assert.equal(both.text, '+57 yard · über 18→19');
    assert.match(both.title, /Yard 399 → 456 tiles; Übersquadrat 18×18 → 19×19/);
    assert.equal(A.formatDelta(delta, [17]), null); // nothing grows at z17
    assert.equal(A.formatDelta(delta, [14]).text, '+57 yard · über 18→19');
});

test('formatDelta names squadratinho gains and reads string zoom keys', () => {
    const delta = {
        '17': { yard: { before: 10, after: 12 }, ubersquadrat: { before: 4, after: 4 } },
        '14': { yard: { before: 5, after: 5 }, ubersquadrat: { before: 3, after: 4 } },
    };
    assert.equal(A.formatDelta(delta, [14, 17]).text, 'über 3→4 · +2 yardinho');
    assert.equal(A.formatDelta(delta, [17]).text, '+2 yardinho');
});

test('formatDelta is null with no gains or no data', () => {
    const flat = { 14: { yard: { before: 1, after: 1 }, ubersquadrat: { before: 2, after: 2 } } };
    assert.equal(A.formatDelta(flat, [14]), null);
    assert.equal(A.formatDelta(null, [14]), null);
    assert.equal(A.formatDelta({}, [14, 17]), null);
});

test('formatDelta can leave out the grow mode\'s own achievement (#638, #639)', () => {
    const delta = { 14: { yard: { before: 412, after: 469 }, ubersquadrat: { before: 18, after: 19 } } };
    assert.equal(A.formatDelta(delta, [14], { zoom: 14, kind: 'yard' }).text, 'über 18→19');
    assert.equal(A.formatDelta(delta, [14], { zoom: 14, kind: 'uber' }).text, '+57 yard');
    assert.equal(A.formatDelta(delta, [14], { zoom: 17, kind: 'yard' }).text, '+57 yard · über 18→19');
});

test('grow-mode card text (#638, #639)', () => {
    assert.equal(A.formatUberProgress(19, 23, 23, 14), 'Completes 19×19 übersquadrat');
    assert.equal(A.formatUberProgress(19, 12, 23, 14), '12 of 23 tiles toward 19×19');
    assert.equal(A.formatUberProgress(9, 5, 5, 17), 'Completes 9×9 übersquadratinho');
    assert.equal(A.formatYardChange(412, 469, 14), 'Yard 412 → 469 (+57)');
    assert.equal(A.formatYardChange(30, 31, 17), 'Yardinho 30 → 31 (+1)');
    assert.equal(A.formatSquareSummary({ side: 19, missingCount: 23 }, '14 mi'), '19×19 needs 23 tiles · ~14 mi');
    assert.equal(A.formatSquareSummary({ side: 2, missingCount: 1 }, ''), '2×2 needs 1 tile');
    assert.deepEqual([0, 1, 2, 3, 50].map(A.gainBucket), [0, 1, 1, 2, 2]);
});
