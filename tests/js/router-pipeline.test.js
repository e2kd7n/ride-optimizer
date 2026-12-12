// Unit tests for the own router's M1 data pipeline (#646): the .osm.pbf
// reader (tools/router/lib/pbf.js) on a tiny hand-encoded file, Geofabrik
// extract selection (lib/extract.js), the area build's buffer, and the
// publisher's rebuild rule (publish.js).
// Run: node --test tests/js   (also run from pytest via tests/test_explore_js.py)
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const os = require('node:os');
const zlib = require('node:zlib');

const ROOT = path.join(__dirname, '..', '..');
const { readArea } = require(path.join(ROOT, 'tools', 'router', 'lib', 'pbf.js'));
const { pickExtract } = require(path.join(ROOT, 'tools', 'router', 'lib', 'extract.js'));
const { bufferBbox } = require(path.join(ROOT, 'tools', 'router', 'lib', 'area_build.js'));
const { buildReason } = require(path.join(ROOT, 'tools', 'router', 'publish.js'));
const { buildGraph } = require(path.join(ROOT, 'tools', 'router', 'lib', 'build.js'));

// ── A minimal protobuf / .osm.pbf writer ─────────────────────────────

function varint(n) {
    const out = [];
    while (n >= 128) { out.push((n % 128) | 128); n = Math.floor(n / 128); }
    out.push(n);
    return Buffer.from(out);
}
const zz = (n) => (n >= 0 ? 2 * n : -2 * n - 1);
const key = (f, w) => varint(f * 8 + w);
const vField = (f, n) => Buffer.concat([key(f, 0), varint(n)]);
const bField = (f, b) => Buffer.concat([key(f, 2), varint(b.length), Buffer.from(b)]);
const packed = (f, nums, enc = (x) => x) => bField(f, Buffer.concat(nums.map(n => varint(enc(n)))));
const deltas = (xs) => xs.map((x, i) => x - (i ? xs[i - 1] : 0));

function fileBlock(type, payload) {
    const blob = Buffer.concat([vField(2, payload.length), bField(3, zlib.deflateSync(payload))]);
    const header = Buffer.concat([bField(1, type), vField(3, blob.length)]);
    const len = Buffer.alloc(4); len.writeUInt32BE(header.length);
    return Buffer.concat([len, header, blob]);
}

function primitiveBlock(strings, groups) {
    const st = Buffer.concat(strings.map(s => bField(1, Buffer.from(s, 'utf8'))));
    return Buffer.concat([bField(1, st), ...groups.map(g => bField(2, g))]);
}

/** nodes: [{id, lat, lon, tags?}] with tags as [[k, v], ...] string-table indices. */
function denseGroup(nodes) {
    const lat = nodes.map(n => Math.round(n.lat * 1e7)), lon = nodes.map(n => Math.round(n.lon * 1e7));
    const kv = [];
    for (const n of nodes) { for (const [k, v] of n.tags || []) kv.push(k, v); kv.push(0); }
    const dense = Buffer.concat([
        packed(1, deltas(nodes.map(n => n.id)), zz),
        packed(8, deltas(lat), zz), packed(9, deltas(lon), zz),
        packed(10, kv),
    ]);
    return bField(2, dense);
}

function wayGroup(ways) {
    return Buffer.concat(ways.map(w => bField(3, Buffer.concat([
        vField(1, w.id),
        packed(2, w.tags.map(t => t[0])), packed(3, w.tags.map(t => t[1])),
        packed(8, deltas(w.refs), zz),
    ]))));
}

const STRINGS = ['', 'highway', 'residential', 'traffic_signals', 'name', 'Main St', 'building', 'yes', 'footway'];
const S = Object.fromEntries(STRINGS.map((s, i) => [s, i]));

function writePbf({ unsorted = false } = {}) {
    const header = Buffer.concat([
        bField(4, Buffer.from('OsmSchema-V0.6')), bField(4, Buffer.from('DenseNodes')),
        vField(32, 1765400000), // 2025-12-10T20:53:20Z
    ]);
    // A street along lat 42.000 from lon -88.000 to -87.990; node 4 is
    // outside the box (lat 43), so way 100 is cut in two runs. A building
    // way and a footpath too.
    const nodes = [
        { id: 1, lat: 42.0, lon: -88.0 },
        { id: 2, lat: 42.0, lon: -87.998, tags: [[S.highway, S.traffic_signals]] },
        { id: 3, lat: 42.0, lon: -87.996 },
        { id: 4, lat: 43.0, lon: -87.994 },
        { id: 5, lat: 42.0, lon: -87.992 },
        { id: 6, lat: 42.0, lon: -87.990 },
        { id: 7, lat: 42.001, lon: -87.998 },
        { id: 8, lat: 42.001, lon: -87.997 },
        { id: 9, lat: 42.002, lon: -87.997 },
    ];
    const ways = [
        { id: 100, refs: [1, 2, 3, 4, 5, 6], tags: [[S.highway, S.residential], [S.name, S['Main St']]] },
        { id: 101, refs: [7, 8, 9, 7], tags: [[S.building, S.yes]] },
        { id: 102, refs: [2, 7], tags: [[S.highway, S.footway]] },
    ];
    const nodeBlock = fileBlock('OSMData', primitiveBlock(STRINGS, [denseGroup(nodes)]));
    const wayBlock = fileBlock('OSMData', primitiveBlock(STRINGS, [wayGroup(ways)]));
    const relBlock = fileBlock('OSMData', primitiveBlock(STRINGS, [bField(4, vField(1, 900))]));
    const body = unsorted ? [wayBlock, nodeBlock] : [nodeBlock, wayBlock, relBlock];
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'pbf-')), 'mini.osm.pbf');
    fs.writeFileSync(file, Buffer.concat([fileBlock('OSMHeader', header), ...body]));
    return file;
}

const BOX = [41.99, -88.01, 42.01, -87.98];

test('readArea keeps highway ways inside the box, cut into runs at the edge', () => {
    const osm = readArea(writePbf(), { bbox: BOX });
    const ways = osm.elements.filter(e => e.type === 'way');
    assert.deepEqual(ways.map(w => [w.id, w.nodes]), [[100, [1, 2, 3]], [100, [5, 6]], [102, [2, 7]]]);
    assert.equal(ways[0].tags.name, 'Main St');
    const nodes = new Map(osm.elements.filter(e => e.type === 'node').map(n => [n.id, n]));
    assert.deepEqual([...nodes.keys()].sort((a, b) => a - b), [1, 2, 3, 5, 6, 7]); // not 4 (outside), not 8/9 (building)
    assert.deepEqual(nodes.get(2).tags, { highway: 'traffic_signals' });
    assert.equal(nodes.get(1).tags, undefined);
    assert.ok(Math.abs(nodes.get(6).lon + 87.99) < 1e-9 && nodes.get(6).lat === 42);
    assert.equal(osm.osm3s.timestamp_osm_base, '2025-12-10T20:53:20Z');
    assert.equal(osm.stats.nodesRead, 9);
    assert.equal(osm.stats.waysKept, 2);
});

test('the PBF output builds a graph like Overpass JSON does', () => {
    const osm = readArea(writePbf(), { bbox: BOX });
    const { graph, stats } = buildGraph(osm, { area: 't', bbox: BOX });
    assert.equal(stats.walkEdges, 1);
    // Run 1 (1-2-3) is split at node 2 where the footway joins; run 2 (5-6) is separate.
    assert.equal(stats.rideEdges, 3);
    assert.equal(graph.osmTimestamp, '2025-12-10T20:53:20Z');
});

test('readArea refuses a file that is not sorted', () => {
    assert.throws(() => readArea(writePbf({ unsorted: true }), { bbox: BOX }), /not sorted/);
});

test('readArea refuses a file that is not an .osm.pbf', () => {
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'pbf-')), 'empty.osm.pbf');
    fs.writeFileSync(file, '');
    assert.throws(() => readArea(file, { bbox: BOX }), /OSMHeader/);
});

// ── Extract selection ────────────────────────────────────────────────

const square = (w, s, e, n) => ({ type: 'Polygon', coordinates: [[[w, s], [e, s], [e, n], [w, n], [w, s]]] });
const feature = (id, geometry) => ({ properties: { id, name: id, urls: { pbf: `https://example.test/${id}-latest.osm.pbf` } }, geometry });
const INDEX = {
    features: [
        feature('us-midwest', square(-104, 36, -80, 49.5)),
        feature('illinois', square(-91.6, 36.9, -87.0, 42.6)),
        feature('indiana', square(-88.2, 37.7, -84.7, 41.8)),
        // A donut: the hole must not count as covered.
        feature('donut', { type: 'Polygon', coordinates: [
            [[-90, 40], [-86, 40], [-86, 44], [-90, 44], [-90, 40]],
            [[-89, 41], [-87, 41], [-87, 43], [-89, 43], [-89, 41]],
        ] }),
        { properties: { id: 'no-urls' }, geometry: square(-180, -90, 180, 90) },
    ],
};

test('pickExtract takes the smallest extract holding the whole area', () => {
    assert.equal(pickExtract(INDEX, [41.92, -87.93, 42.20, -87.62]).id, 'illinois');
    // Straddles the Illinois–Indiana line: only the region covers it.
    assert.equal(pickExtract(INDEX, [41.5, -88.5, 41.7, -86.9]).id, 'us-midwest');
    assert.equal(pickExtract(INDEX, [10, 10, 11, 11]), null);
    const ex = pickExtract(INDEX, [41.92, -87.93, 42.20, -87.62]);
    assert.equal(ex.md5, ex.pbf + '.md5');
});

test('bufferBbox grows the box by about a kilometre each side', () => {
    const [s, w, n, e] = bufferBbox([42.0, -88.0, 42.1, -87.9], 1);
    assert.ok(Math.abs((42.0 - s) * 111.32 - 1) < 0.01);
    assert.ok(Math.abs((w + 88.0) * 111.32 * Math.cos(42.05 * Math.PI / 180) + 1) < 0.01);
    assert.ok(n > 42.1 && e > -87.9);
});

// ── Publisher ────────────────────────────────────────────────────────

test('publish rebuilds missing, moved and old packages only', () => {
    const recent = new Date(Date.now() - 3 * 86400000).toISOString();
    const old = new Date(Date.now() - 40 * 86400000).toISOString();
    const area = (status, osmTimestamp) => ({ status, package: status === 'missing' ? null : { manifest: { osmTimestamp }, installed_at: recent } });
    assert.equal(buildReason(area('missing'), 28), 'no package yet');
    assert.equal(buildReason(area('stale', recent), 28), 'area was moved or resized');
    assert.match(buildReason(area('current', old), 28), /40 days old/);
    assert.equal(buildReason(area('current', recent), 28), null);
});
