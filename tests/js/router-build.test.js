// Unit tests for the own router graph build + package format (#645):
// tools/router/lib/build.js and static/js/router/graph-format.js, on a
// hand-written fixture modelled on the Lake–Cook pattern (two dead-end
// streets joined by a footpath).
// Run: node --test tests/js   (also run from pytest via tests/test_explore_js.py)
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');

const ROOT = path.join(__dirname, '..', '..');
const F = require(path.join(ROOT, 'static', 'js', 'router', 'graph-format.js'));
const { buildGraph } = require(path.join(ROOT, 'tools', 'router', 'lib', 'build.js'));

const OSM = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures', 'router', 'mini-overpass.json'), 'utf8'));
const BBOX = [42.149, -87.806, 42.161, -87.789];
const build = (opts = {}) => buildGraph(OSM, { area: 'mini', bbox: BBOX, ...opts });

/** Look an edge up by its OSM way id (first one if the way was split). */
const byWay = (graph, way) => graph.edges.filter(e => e.way === way);
const nodeAt = (graph, i) => [graph.nodes[i].lat, graph.nodes[i].lon];

test('ways are cut into edges at shared nodes only', () => {
    const { graph, stats } = build();
    // 100 is split at node 2 (shared with 104 and 107); the rest stay whole.
    assert.equal(byWay(graph, 100).length, 2);
    for (const w of [101, 102, 104, 105, 106, 107, 109]) assert.equal(byWay(graph, w).length, 1, `way ${w}`);
    assert.equal(stats.edges, 9);
    assert.equal(stats.nodes, 10); // 1,2,3,5,7,10,12,13,14,21 — mid-way nodes 4,6,11 are geometry only
    assert.equal(stats.walkEdges, 1);
});

test('excluded ways are not in the graph', () => {
    const { graph, stats } = build();
    assert.equal(byWay(graph, 108).length, 0); // motorway
    assert.equal(byWay(graph, 103).length, 0); // sidewalk
    assert.equal(stats.droppedSidewalkWays, 1);
    assert.equal(byWay(build({ keepSidewalks: true }).graph, 103).length, 1);
});

test('the footpath joining two dead ends is a walk edge with its bollard flagged', () => {
    const { graph } = build();
    const [e] = byWay(graph, 101);
    assert.equal(e.flags & F.EDGE_MODE_MASK, F.MODE_WALK);
    assert.ok(e.flags & F.EDGE_BARRIER);
    assert.equal(e.geom.length, 3);
    assert.ok(Math.abs(e.len - 111.2) < 1, `len ${e.len}`);
    // Both ends are the dead-end streets' ends.
    const ends = [nodeAt(graph, e.from), nodeAt(graph, e.to)].map(p => p[0]).sort();
    assert.deepEqual(ends, [42.152, 42.153]);
});

test('oneway edges run with traffic; oneway:-1 ways are reversed; oneway:bicycle=no is two-way', () => {
    const { graph } = build();
    const [w104] = byWay(graph, 104);
    assert.ok(w104.flags & F.EDGE_ONEWAY);
    assert.equal(graph.nodes[w104.from].lon, -87.8); // starts at node 2
    const [w105] = byWay(graph, 105);
    assert.equal(w105.flags & F.EDGE_ONEWAY, 0);
    const [w106] = byWay(graph, 106);
    assert.ok(w106.flags & F.EDGE_ONEWAY);
    assert.equal(graph.nodes[w106.from].lon, -87.805); // reversed: 13 → 12
    assert.equal((w106.flags >> F.EDGE_SURFACE_SHIFT) & 3, F.SURFACE.unpaved);
    assert.equal(F.CLASSES[(w106.flags >> F.EDGE_CLASS_SHIFT) & 15], 'tertiary');
});

test('busy roads and turn-relevant nodes are flagged', () => {
    const { graph } = build();
    assert.ok(byWay(graph, 109)[0].flags & F.EDGE_BUSY);
    assert.equal(byWay(graph, 107)[0].flags & F.EDGE_BUSY, 0);
    const signals = graph.nodes.filter(n => n.flags & F.NODE_SIGNALS);
    assert.equal(signals.length, 1);
    assert.equal(signals[0].lat, 42.151);
});

test('encode → decode round-trips nodes, edges, geometry and tiles', () => {
    const { graph } = build();
    const { bin, manifest } = F.encodeGraph(graph);
    assert.equal(bin.length % 4, 0);
    const json = JSON.parse(JSON.stringify(manifest));
    const g = F.decodeGraph(bin, json);
    assert.equal(g.nodeCount, graph.nodes.length);
    assert.equal(g.edgeCount, graph.edges.length);
    graph.edges.forEach((e, i) => {
        assert.equal(g.edgeFrom[i], e.from);
        assert.equal(g.edgeTo[i], e.to);
        assert.equal(g.edgeFlags[i], e.flags);
        assert.equal(g.edgeWay[i], e.way);
        assert.ok(Math.abs(g.edgeLen[i] - e.len) < 0.01);
        const geom = g.edgeGeometry(i);
        assert.equal(geom.length, e.geom.length);
        geom.forEach((p, k) => {
            assert.ok(Math.abs(p[0] - e.geom[k][0]) < 1e-6 && Math.abs(p[1] - e.geom[k][1]) < 1e-6);
        });
        for (const z of [14, 17]) assert.deepEqual(g.edgeTiles(i, z), F.polylineTiles(e.geom, z));
    });
});

test('long straight segments survive int16 geometry deltas', () => {
    const graph = {
        area: 't', bbox: [42.0, -88.0, 42.2, -87.8],
        nodes: [{ lat: 42.0, lon: -88.0, flags: 0 }, { lat: 42.2, lon: -87.8, flags: 0 }],
        edges: [{ from: 0, to: 1, len: 1, flags: F.MODE_RIDE, way: 1, geom: [[42.0, -88.0], [42.1, -88.0], [42.2, -87.8]] }],
    };
    const { bin, manifest } = F.encodeGraph(graph);
    const geom = F.decodeGraph(bin, manifest).edgeGeometry(0);
    // 0.1° = 100000 µdeg needs filler points; the real vertex is still there exactly.
    assert.ok(geom.length > 3);
    assert.ok(geom.some(p => Math.abs(p[0] - 42.1) < 1e-9 && Math.abs(p[1] + 88.0) < 1e-9));
    assert.deepEqual(geom[geom.length - 1], [42.2, -87.8]);
});

test('segmentTiles matches the backend supercover walk', () => {
    // Diagonal across a z14 corner: must include both side tiles, like
    // coverage_tracker._segment_tiles, not just the end tiles.
    const tiles = F.polylineTiles([[42.0, -87.70], [42.03, -87.66]], 14);
    const a = F.latLonToTile(42.0, -87.70, 14), b = F.latLonToTile(42.03, -87.66, 14);
    assert.deepEqual(tiles[0], [a.x, a.y]);
    assert.deepEqual(tiles[tiles.length - 1], [b.x, b.y]);
    // 4-connected chain: each step moves one tile in x or y.
    for (let i = 1; i < tiles.length; i++) {
        assert.equal(Math.abs(tiles[i][0] - tiles[i - 1][0]) + Math.abs(tiles[i][1] - tiles[i - 1][1]), 1);
    }
});

test('tile index and roadless runs come from the edge tiles', () => {
    const { graph } = build();
    const { bin, manifest } = F.encodeGraph(graph);
    const g = F.decodeGraph(bin, manifest);
    const idx = g.buildTileIndex(17);
    const e = byWay(graph, 101)[0];
    const ei = graph.edges.indexOf(e);
    const [x, y] = g.edgeTiles(ei, 17)[0];
    const c = (y - idx.grid.y0) * idx.grid.w + (x - idx.grid.x0);
    assert.ok(Array.from(idx.edges.slice(idx.off[c], idx.off[c + 1])).includes(ei));

    const runs = g.roadlessRuns(17);
    const roadless = new Set();
    for (const [ry, x0, x1] of runs) for (let rx = x0; rx <= x1; rx++) roadless.add(`${rx},${ry}`);
    // A tile an edge crosses is never roadless; the bbox has plenty that are.
    for (let i = 0; i < g.edgeCount; i++) for (const [tx, ty] of g.edgeTiles(i, 17)) assert.ok(!roadless.has(`${tx},${ty}`));
    assert.ok(roadless.size > 0);
    // Ride-only roadless is a superset (the footpath's tiles join it).
    const rideOnly = g.roadlessRuns(17, null, (i) => g.mode(i) === F.MODE_RIDE);
    const count = (rs) => rs.reduce((s, r) => s + r[2] - r[1] + 1, 0);
    assert.ok(count(rideOnly) >= count(runs));
});

test('edgesInBox finds edges by area', () => {
    const { graph } = build();
    const { bin, manifest } = F.encodeGraph(graph);
    const g = F.decodeGraph(bin, manifest);
    assert.equal(g.edgesInBox(BBOX).length, g.edgeCount);
    assert.equal(g.edgesInBox([10, 10, 10.1, 10.1]).length, 0);
});

test('decodeGraph rejects an unknown format version', () => {
    const { bin, manifest } = F.encodeGraph(build().graph);
    assert.throws(() => F.decodeGraph(bin, { ...manifest, version: 999 }), /Unsupported/);
});
