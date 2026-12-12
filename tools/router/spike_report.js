#!/usr/bin/env node
/**
 * Own router M0 spike (#645): measure a built graph package and check it
 * against the issue's exit criteria.
 *
 * usage: node tools/router/spike_report.js [static/router-debug/chicago-north]
 *
 * Reports
 *   - size (raw / gzip / brotli) and counts, from the manifest;
 *   - load + parse time in node, as a proxy for the browser: read, decode
 *     the typed-array views, derive the z14/z17 tile → edges indexes and the
 *     roadless sets, decode every edge's geometry (what drawing costs);
 *   - Lake–Cook cut-throughs: walk networks that join two or more dead-end streets,
 *     near the county line (lat 42.14–42.165), with their OSM way ids;
 *   - roadless tiles vs. an approximate Lake Michigan shoreline (the
 *     explore_benchmark SHORE polyline, extended north to Highland Park).
 */
'use strict';

const fs = require('fs');
const path = require('path');
const F = require(path.join(__dirname, '..', '..', 'static', 'js', 'router', 'graph-format.js'));

const dir = path.resolve(process.argv[2] || path.join(__dirname, '..', '..', 'static', 'router-debug', 'chicago-north'));
const manifest = JSON.parse(fs.readFileSync(path.join(dir, 'manifest.json'), 'utf8'));

// ── Load + parse timing ─────────────────────────────────────────
function loadOnce() {
    const t = [process.hrtime.bigint()];
    const buf = fs.readFileSync(path.join(dir, 'graph.bin'));
    t.push(process.hrtime.bigint());
    const ab = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
    const g = F.decodeGraph(ab, manifest);
    t.push(process.hrtime.bigint());
    const i14 = g.buildTileIndex(14), i17 = g.buildTileIndex(17);
    t.push(process.hrtime.bigint());
    const r14 = g.roadlessRuns(14), r17 = g.roadlessRuns(17);
    t.push(process.hrtime.bigint());
    let pts = 0;
    for (let e = 0; e < g.edgeCount; e++) pts += g.edgeGeometry(e).length;
    t.push(process.hrtime.bigint());
    const d = (i) => Number(t[i + 1] - t[i]) / 1e6;
    return { g, i14, i17, r14, r17, pts, ms: { read: d(0), decode: d(1), tileIndexes: d(2), roadless: d(3), allGeometry: d(4) } };
}
const runs = [];
for (let i = 0; i < 7; i++) runs.push(loadOnce());
const median = (k) => runs.map(r => r.ms[k]).sort((a, b) => a - b)[3];
const { g, r14, r17 } = runs[0];
// Way ids live in the ways.bin debug sidecar since format v2 (#646).
if (fs.existsSync(path.join(dir, 'ways.bin'))) g.attachWays(fs.readFileSync(path.join(dir, 'ways.bin')));

const mb = (b) => (b / 1048576).toFixed(2) + ' MiB';
const s = manifest.build || {};
console.log(`# ${manifest.area}  bbox ${manifest.bbox.join(',')}  OSM ${manifest.osmTimestamp}${s.keepSidewalks ? '  (sidewalks kept)' : ''}`);
console.log(`nodes ${manifest.nodes}  edges ${manifest.edges}  geometry points ${manifest.geomPoints}`);
if (s.stats) {
    const st = s.stats;
    console.log(`ride edges ${st.rideEdges} (${st.rideKm.toFixed(0)} km)  walk edges ${st.walkEdges} (${st.walkKm.toFixed(0)} km)`);
    console.log(`ways: highway ${st.highwayWays} → kept ${st.keptWays}; sidewalk/crossing dropped ${st.droppedSidewalkWays}; by class ${JSON.stringify(st.keptByClass)}`);
}
if (s.sizes) console.log(`size: ${mb(s.sizes.raw)} raw, ${mb(s.sizes.gzip9)} gzip -9`);
if (s.timingsMs) console.log(`build: read OSM ${s.timingsMs.read.toFixed(0)} ms, graph ${s.timingsMs.buildGraph.toFixed(0)} ms, encode ${s.timingsMs.encode.toFixed(0)} ms`);
const first = runs[0].ms;
console.log('load+parse (node, ms)   first   median of 7');
for (const k of Object.keys(first)) console.log(`  ${k.padEnd(14)} ${first[k].toFixed(1).padStart(8)} ${median(k).toFixed(1).padStart(8)}`);
const core = ['read', 'decode', 'tileIndexes', 'roadless'];
console.log(`  ${'= ready'.padEnd(14)} ${core.reduce((a, k) => a + first[k], 0).toFixed(1).padStart(8)} ${core.reduce((a, k) => a + median(k), 0).toFixed(1).padStart(8)}   (without drawing all geometry)`);
const heap = process.memoryUsage();
console.log(`memory: rss ${mb(heap.rss)}, arrayBuffers ${mb(heap.arrayBuffers)} (7 loads held)`);

// ── Lake–Cook cut-throughs ──────────────────────────────────────
const rideDeg = new Uint16Array(g.nodeCount);
const anyDeg = new Uint16Array(g.nodeCount);
for (let e = 0; e < g.edgeCount; e++) {
    anyDeg[g.edgeFrom[e]]++; anyDeg[g.edgeTo[e]]++;
    if (g.mode(e) === F.MODE_RIDE) { rideDeg[g.edgeFrom[e]]++; rideDeg[g.edgeTo[e]]++; }
}
const lat = (n) => g.nodeLat[n] / F.MICRO, lon = (n) => g.nodeLon[n] / F.MICRO;
const deadEnd = (n) => rideDeg[n] === 1;
// Union-find over one mode's edges: walk components (a footpath network
// cut into many edges) and ride components (what's reachable by riding).
function components(modeWanted) {
    const parent = new Uint32Array(g.nodeCount).map((_, i) => i);
    const find = (x) => { while (parent[x] !== x) { parent[x] = parent[parent[x]]; x = parent[x]; } return x; };
    for (let e = 0; e < g.edgeCount; e++) {
        if (g.mode(e) !== modeWanted) continue;
        const a = find(g.edgeFrom[e]), b = find(g.edgeTo[e]);
        if (a !== b) parent[a] = b;
    }
    return find;
}
const walkComp = components(F.MODE_WALK), rideComp = components(F.MODE_RIDE);
const comps = new Map(); // walk component root → {len, ways, deadEnds:Set, rideComps:Set, lat, lon}
for (let e = 0; e < g.edgeCount; e++) {
    if (g.mode(e) !== F.MODE_WALK) continue;
    const r = walkComp(g.edgeFrom[e]);
    let c = comps.get(r);
    if (!c) { c = { len: 0, ways: new Set(), deadEnds: new Set(), rideComps: new Set(), lat: lat(g.edgeFrom[e]), lon: lon(g.edgeFrom[e]) }; comps.set(r, c); }
    c.len += g.edgeLen[e];
    if (g.edgeWay) c.ways.add(g.edgeWay[e]);
    for (const n of [g.edgeFrom[e], g.edgeTo[e]]) {
        if (deadEnd(n)) c.deadEnds.add(n);
        if (rideDeg[n] > 0) c.rideComps.add(rideComp(n));
    }
}
const cut = [...comps.values()].filter(c => c.deadEnds.size >= 2);
const bridges = [...comps.values()].filter(c => c.rideComps.size >= 2);
const inBand = (c) => c.lat >= 42.14 && c.lat <= 42.165;
console.log(`\nwalk networks (connected walk edges): ${comps.size}`);
console.log(`  joining 2+ dead-end streets (cut-throughs): ${cut.length} (${cut.filter(c => c.len <= 300).length} with ≤ 300 m of walking); near the Lake–Cook county line (lat 42.140–42.165): ${cut.filter(inBand).length}`);
console.log(`  joining otherwise-separate ride networks: ${bridges.length}`);
for (const c of cut.filter(inBand).sort((a, b) => a.lon - b.lon).slice(0, 30)) {
    console.log(`  ${c.lat.toFixed(5)},${c.lon.toFixed(5)}  ${Math.round(c.len)} m walk, ${c.deadEnds.size} dead ends  ways ${[...c.ways].slice(0, 4).map(w => 'way/' + w).join(' ')}`);
}
const lens = [];
for (let e = 0; e < g.edgeCount; e++) if (g.mode(e) === F.MODE_WALK) lens.push(g.edgeLen[e]);
lens.sort((a, b) => a - b);
const pct = (p) => lens[Math.floor(p * (lens.length - 1))].toFixed(0);
console.log(`walk edge length m: p50 ${pct(0.5)}, p90 ${pct(0.9)}, p99 ${pct(0.99)}; over 300 m: ${lens.filter(l => l > 300).length} of ${lens.length}`);

// ── Roadless vs. the lake ───────────────────────────────────────
const SHORE = [[41.90, -87.62], [41.97, -87.650], [41.99, -87.653], [42.005, -87.662], [42.02, -87.666], [42.04, -87.671], [42.06, -87.675],
    [42.08, -87.677], [42.10, -87.70], [42.12, -87.725], [42.14, -87.745], [42.17, -87.765], [42.21, -87.78]];
const shoreLon = (la) => {
    for (let i = 1; i < SHORE.length; i++) {
        if (la <= SHORE[i][0]) {
            const [a, lo] = SHORE[i - 1], [b, lob] = SHORE[i];
            return lo + (lob - lo) * (la - a) / (b - a);
        }
    }
    return SHORE[SHORE.length - 1][1];
};
const KM_PER_DEG_LON = 111.32 * Math.cos(42.05 * Math.PI / 180);
function lakeReport(zoom, runsAll, marginKm) {
    const set = new Set();
    for (const [y, x0, x1] of runsAll) for (let x = x0; x <= x1; x++) set.add(x * 1e7 + y);
    const b = F.tileGrid(manifest.bbox, zoom);
    let lake = 0, lakeRoadless = 0, land = 0, landRoadless = 0, total = 0;
    for (let y = b.y0; y < b.y0 + b.h; y++) for (let x = b.x0; x < b.x0 + b.w; x++) {
        total++;
        const [S, W, N, E] = F.tileBounds(x, y, zoom);
        const shoreW = Math.min(shoreLon(S), shoreLon(N)), shoreE = Math.max(shoreLon(S), shoreLon(N));
        const isRoadless = set.has(x * 1e7 + y);
        if ((W - shoreE) * KM_PER_DEG_LON > marginKm) { lake++; if (isRoadless) lakeRoadless++; }
        else if ((shoreW - E) * KM_PER_DEG_LON > marginKm) { land++; if (isRoadless) landRoadless++; }
    }
    return { zoom, total, roadless: set.size, lake, lakeRoadless, land, landRoadless };
}
const rideOnly = (e) => g.mode(e) === F.MODE_RIDE;
for (const [z, rs, rsRide] of [[14, r14, g.roadlessRuns(14, null, rideOnly)], [17, r17, g.roadlessRuns(17, null, rideOnly)]]) {
    const r = lakeReport(z, rs, z === 14 ? 0.3 : 0.15);
    const rr = lakeReport(z, rsRide, z === 14 ? 0.3 : 0.15);
    console.log(`\nz${z}: ${r.total} tiles in the bbox; roadless ${r.roadless} (ride-only roadless ${rr.roadless})`);
    console.log(`  clearly lake (east of the shoreline): ${r.lake} tiles, ${r.lakeRoadless} roadless (${(100 * r.lakeRoadless / Math.max(1, r.lake)).toFixed(1)}%)`);
    console.log(`  clearly land (west of the shoreline): ${r.land} tiles, ${r.landRoadless} roadless (${(100 * r.landRoadless / Math.max(1, r.land)).toFixed(1)}%), ride-only ${rr.landRoadless}`);
}
