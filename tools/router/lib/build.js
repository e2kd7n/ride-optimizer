/**
 * OSM elements ({elements: [node…, way…]}, from Overpass JSON or the PBF
 * reader in ./pbf.js) → routable street + path
 * graph, ready for graph-format.encodeGraph(). Pure: no I/O, so it's unit-
 * tested on a small fixture (tests/js/router-build.test.js).
 *
 * Topology (ARCHITECTURE.md §4.1 step 3): each usable way is cut into edges
 * at every node shared with another usable way (and at its ends). An edge
 * keeps its full geometry, so its per-tile crossings stay exact without
 * further splitting. A oneway:-1 way is reversed so a oneway edge always
 * runs from → to.
 */
'use strict';

const path = require('path');
const F = require(path.join(__dirname, '..', '..', '..', 'static', 'js', 'router', 'graph-format.js'));
const { classifyWay, nodeFlags } = require('./access_model');

function edgeFlags(c, barrier) {
    let f = c.mode === 'ride' ? F.MODE_RIDE : F.MODE_WALK;
    if (c.oneway) f |= F.EDGE_ONEWAY;
    if (c.busy) f |= F.EDGE_BUSY;
    f |= F.SURFACE[c.surface] << F.EDGE_SURFACE_SHIFT;
    if (barrier) f |= F.EDGE_BARRIER;
    f |= F.CLASSES.indexOf(c.cls) << F.EDGE_CLASS_SHIFT;
    if (c.sidewalk) f |= F.EDGE_SIDEWALK;
    if (c.minorService) f |= F.EDGE_MINOR_SERVICE;
    return f;
}

// Format v2 stores an edge's length as Uint16 decimetres (≤ 6553.5 m) and its
// geometry-point and tile counts as Uint8. Edges are cut well inside that:
// ≤ 5 km keeps even a diagonal edge under ~90 z17 tiles at these latitudes.
const MAX_EDGE_M = 5000;
const MAX_EDGE_POINTS = 200;

/**
 * Cut one edge's points [{id, lat, lon}] into pieces that fit format v2.
 * Pieces are cut at the edge's own OSM nodes; a single hop longer than
 * MAX_EDGE_M first gets interpolated points (id null) that become graph
 * nodes of their own. Short edges come back unchanged, as one piece.
 */
function splitForFormat(pts) {
    const dense = [pts[0]];
    for (let k = 1; k < pts.length; k++) {
        const a = pts[k - 1], b = pts[k];
        const hop = F.haversineM(a.lat, a.lon, b.lat, b.lon);
        const n = Math.ceil(hop / MAX_EDGE_M);
        for (let s = 1; s < n; s++) dense.push({ id: null, lat: a.lat + (b.lat - a.lat) * s / n, lon: a.lon + (b.lon - a.lon) * s / n });
        dense.push(b);
    }
    const pieces = [];
    let start = 0, len = 0;
    for (let k = 1; k < dense.length; k++) {
        const hop = F.haversineM(dense[k - 1].lat, dense[k - 1].lon, dense[k].lat, dense[k].lon);
        if (k - 1 > start && (len + hop > MAX_EDGE_M || k - start > MAX_EDGE_POINTS)) {
            pieces.push(dense.slice(start, k));
            start = k - 1; len = 0;
        }
        len += hop;
    }
    pieces.push(dense.slice(start));
    return pieces;
}

/**
 * @param {{elements: object[], osm3s?: {timestamp_osm_base?: string}}} osm
 * @param {{area: string, bbox: number[], keepSidewalks?: boolean, keepSteps?: boolean}} opts
 * @returns {{graph, stats}}
 */
function buildGraph(osm, opts) {
    const nodes = new Map();
    const ways = [];
    for (const el of osm.elements) {
        if (el.type === 'node') nodes.set(el.id, el);
        else if (el.type === 'way') ways.push(el);
    }

    const stats = {
        osmNodes: nodes.size, osmWays: ways.length, highwayWays: 0, keptWays: 0,
        droppedSidewalkWays: 0, keptByMode: { ride: 0, walk: 0 }, keptByClass: {},
    };

    // 1. Classify ways and count how many usable way-slots touch each node.
    const kept = [];
    const uses = new Map();
    for (const w of ways) {
        if (!w.tags || !w.tags.highway) continue;
        stats.highwayWays++;
        const c = classifyWay(w.tags, opts);
        if (!c) {
            if (w.tags.highway === 'footway' && (w.tags.footway === 'sidewalk' || w.tags.footway === 'crossing')) stats.droppedSidewalkWays++;
            continue;
        }
        const refs = w.nodes.filter(id => nodes.has(id));
        if (refs.length < 2) continue;
        kept.push({ id: w.id, refs, c });
        stats.keptWays++;
        stats.keptByMode[c.mode]++;
        stats.keptByClass[c.cls] = (stats.keptByClass[c.cls] || 0) + 1;
        refs.forEach((id, i) => {
            // Ends count twice so a way's endpoints are always vertices.
            const end = i === 0 || i === refs.length - 1;
            uses.set(id, (uses.get(id) || 0) + (end ? 2 : 1));
        });
    }

    // 2. Cut ways into edges at vertices (nodes used by >1 way-slot).
    const vertexIndex = new Map();
    const graphNodes = [];
    const vertex = (id) => {
        let i = vertexIndex.get(id);
        if (i === undefined) {
            const n = nodes.get(id);
            i = graphNodes.length;
            vertexIndex.set(id, i);
            graphNodes.push({ lat: n.lat, lon: n.lon, flags: nodeFlags(n.tags, F) });
        }
        return i;
    };
    // A point inserted to split a very long single hop: a graph node of its own.
    const synthetic = (lat, lon) => { graphNodes.push({ lat, lon, flags: 0 }); return graphNodes.length - 1; };
    const edges = [];
    const emit = (w, pts) => {
        let len = 0;
        for (let k = 1; k < pts.length; k++) len += F.haversineM(pts[k - 1].lat, pts[k - 1].lon, pts[k].lat, pts[k].lon);
        if (len <= 0) return;
        let barrier = false;
        for (let k = 1; k < pts.length - 1; k++) if (pts[k].id !== null && nodeFlags(nodes.get(pts[k].id).tags, F) & F.NODE_BARRIER) barrier = true;
        const end = (p) => (p.id !== null ? vertex(p.id) : (p.v ?? (p.v = synthetic(p.lat, p.lon))));
        edges.push({
            from: end(pts[0]), to: end(pts[pts.length - 1]), len,
            flags: edgeFlags(w.c, barrier), way: w.id, geom: pts.map(p => [p.lat, p.lon]),
        });
    };
    for (const w of kept) {
        let refs = w.refs;
        if (w.c.oneway === -1) refs = refs.slice().reverse();
        let start = 0;
        for (let i = 1; i < refs.length; i++) {
            if (i < refs.length - 1 && uses.get(refs[i]) < 2) continue;
            for (const pts of splitForFormat(refs.slice(start, i + 1).map(id => {
                const n = nodes.get(id); return { id, lat: n.lat, lon: n.lon };
            }))) emit(w, pts);
            start = i;
        }
    }

    // 3. Spatial order (z17 row-major) for nodes, then edges by from-node:
    //    neighbours end up near each other, which helps gzip and cache locality.
    const order = graphNodes.map((n, i) => {
        const t = F.latLonToTile(n.lat, n.lon, 17);
        return { i, k: t.y * 1e6 + t.x };
    }).sort((a, b) => a.k - b.k || a.i - b.i);
    const remap = new Uint32Array(graphNodes.length);
    order.forEach((o, j) => { remap[o.i] = j; });
    const sortedNodes = order.map(o => graphNodes[o.i]);
    for (const e of edges) { e.from = remap[e.from]; e.to = remap[e.to]; }
    edges.sort((a, b) => a.from - b.from || a.to - b.to);

    stats.nodes = sortedNodes.length;
    stats.edges = edges.length;
    stats.rideEdges = edges.filter(e => (e.flags & F.EDGE_MODE_MASK) === F.MODE_RIDE).length;
    stats.walkEdges = stats.edges - stats.rideEdges;
    stats.rideKm = edges.reduce((s, e) => s + ((e.flags & F.EDGE_MODE_MASK) === F.MODE_RIDE ? e.len : 0), 0) / 1000;
    stats.walkKm = edges.reduce((s, e) => s + ((e.flags & F.EDGE_MODE_MASK) === F.MODE_WALK ? e.len : 0), 0) / 1000;

    const osmTimestamp = osm.osm3s && osm.osm3s.timestamp_osm_base || null;
    return {
        graph: { area: opts.area, bbox: opts.bbox, osmTimestamp, nodes: sortedNodes, edges },
        stats,
    };
}

module.exports = { buildGraph, splitForFormat, MAX_EDGE_M, MAX_EDGE_POINTS };
