/**
 * Overpass JSON (or any {elements: [node…, way…]}) → routable street + path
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
    const edges = [];
    for (const w of kept) {
        let refs = w.refs;
        if (w.c.oneway === -1) refs = refs.slice().reverse();
        let start = 0;
        for (let i = 1; i < refs.length; i++) {
            if (i < refs.length - 1 && uses.get(refs[i]) < 2) continue;
            const seg = refs.slice(start, i + 1);
            const geom = seg.map(id => { const n = nodes.get(id); return [n.lat, n.lon]; });
            let len = 0;
            for (let k = 1; k < geom.length; k++) len += F.haversineM(geom[k - 1][0], geom[k - 1][1], geom[k][0], geom[k][1]);
            let barrier = false;
            for (let k = 1; k < seg.length - 1; k++) if (nodeFlags(nodes.get(seg[k]).tags, F) & F.NODE_BARRIER) barrier = true;
            if (len > 0) {
                edges.push({
                    from: vertex(seg[0]), to: vertex(seg[seg.length - 1]), len,
                    flags: edgeFlags(w.c, barrier), way: w.id, geom,
                });
            }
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

module.exports = { buildGraph };
