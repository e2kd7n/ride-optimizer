/**
 * graph-format.js — the own router's graph package format (#643; M0 spike
 * #645, format v2 in M1 #646).
 *
 * One module, two users: the offline build (tools/router/build_graph.js,
 * require()d from node) encodes a graph with it, and the browser decodes the
 * same bytes with it (loaded as a plain <script>, exposes window.RouterGraph).
 * Keeping the tile math, flag bits and section layout in one file means the
 * writer and reader can't drift apart. See plans/own-router/ARCHITECTURE.md §4.1.
 *
 * Package = graph.bin (little-endian typed-array sections, each 4-byte aligned)
 *         + manifest.json (area, bbox, counts, tile grids, section table)
 *         + ways.bin, an optional debug sidecar: Uint32[E] OSM way ids.
 *
 * Format v2 sections (N nodes, E edges, G intermediate geometry points). The
 * "Δ" sections are delta-coded (each value is the difference from the one
 * before), and the "count" sections replace v1's Uint32 CSR offset arrays.
 * decodeGraph() rebuilds the absolute arrays and the offsets, so the
 * GraphStore API is the same as v1's:
 *   nodeLatD, nodeLonD Int32[N]    Δ microdegrees (nodes are in z17 row order)
 *   nodeFlags          Uint8[N]    NODE_* bits (turn-relevant: signals, stops, barriers, crossings)
 *   edgeFromD          Uint32[E]   Δ from-node index (edges are sorted by from-node)
 *   edgeTo             Uint32[E]   to-node index; a oneway edge runs from → to
 *   edgeLenDm          Uint16[E]   length in decimetres (≤ 6553.5 m; the build splits longer edges)
 *   edgeFlags          Uint16[E]   EDGE_* bits + class
 *   geomCount          Uint8[E]    intermediate points per edge
 *   geomDelta          Int16[2G]   intermediate points as (dLat, dLon) microdegree
 *                                  deltas, chained from the from-node
 *   t14Count, t17Count Uint8[E]    tiles per edge at z14 / z17
 *   t14                Uint16[..]  tiles the edge crosses at z14, local grid ids
 *   t17                Uint32[..]  same at z17
 *
 * A local tile id is (y - y0) * w + (x - x0) within manifest.tileGrids[z].
 * The tile → edges index and the roadless set are derived on load
 * (buildTileIndex / roadlessRuns), not stored.
 *
 * The data is © OpenStreetMap contributors, ODbL 1.0 (manifest.attribution).
 * A package is a derived database, so it is never published publicly (#653).
 */
(function (root) {
    'use strict';

    const FORMAT_VERSION = 2;
    const ATTRIBUTION = '© OpenStreetMap contributors, ODbL 1.0 (https://www.openstreetmap.org/copyright)';
    // Per-edge limits of format v2; buildGraph() splits edges to stay inside them.
    const MAX_EDGE_DM = 65535;
    const MAX_PER_EDGE = 255;
    const MICRO = 1e6;

    // ── Edge flag bits (Uint16) ────────────────────────────────────
    const MODE_RIDE = 1;
    const MODE_WALK = 2;
    const EDGE_MODE_MASK = 0b11;          // bits 0-1
    const EDGE_ONEWAY = 1 << 2;           // ride only from → to
    const EDGE_BUSY = 1 << 3;             // primary/secondary: optional penalty
    const EDGE_SURFACE_SHIFT = 4;         // bits 4-5: 0 unknown, 1 paved, 2 unpaved
    const EDGE_BARRIER = 1 << 6;          // a barrier node part-way along the edge
    const EDGE_CLASS_SHIFT = 7;           // bits 7-10: CLASSES index
    const EDGE_SIDEWALK = 1 << 11;        // footway=sidewalk|crossing
    const EDGE_MINOR_SERVICE = 1 << 12;   // service=parking_aisle|driveway|drive-through

    const SURFACE = { unknown: 0, paved: 1, unpaved: 2 };
    const CLASSES = [
        'cycleway', 'path', 'residential', 'unclassified', 'tertiary', 'secondary',
        'primary', 'service', 'track', 'footway', 'pedestrian', 'steps', 'bridleway',
        'trunk', 'road', 'other',
    ];

    // ── Node flag bits (Uint8) ─────────────────────────────────────
    const NODE_SIGNALS = 1;    // highway=traffic_signals
    const NODE_STOP = 2;       // highway=stop | give_way
    const NODE_BARRIER = 4;    // barrier=* (not kerb)
    const NODE_CROSSING = 8;   // highway=crossing

    const TILE_ZOOMS = [14, 17];

    // ── Tile math (mirrors src/coverage_tracker.py exactly) ────────

    function tileFloat(lat, lon, zoom) {
        const n = 2 ** zoom;
        const fx = (lon + 180) / 360 * n;
        const fy = (1 - Math.asinh(Math.tan(lat * Math.PI / 180)) / Math.PI) / 2 * n;
        return [fx, fy];
    }

    function latLonToTile(lat, lon, zoom) {
        const [fx, fy] = tileFloat(lat, lon, zoom);
        return { x: Math.floor(fx), y: Math.floor(fy) };
    }

    function tileBounds(x, y, zoom) {
        const n = 2 ** zoom;
        const lat = (t) => Math.atan(Math.sinh(Math.PI * (1 - 2 * t / n))) * 180 / Math.PI;
        return [lat(y + 1), x / n * 360 - 180, lat(y), (x + 1) / n * 360 - 180]; // [S, W, N, E]
    }

    /** Exact tiles a segment crosses (supercover DDA) — a port of
     *  coverage_tracker._segment_tiles, so claims match the backend. Calls
     *  visit(x, y) per tile, in order. */
    function segmentTiles(lat1, lon1, lat2, lon2, zoom, visit) {
        const [fx1, fy1] = tileFloat(lat1, lon1, zoom);
        const [fx2, fy2] = tileFloat(lat2, lon2, zoom);
        let x = Math.trunc(fx1), y = Math.trunc(fy1);
        const x1 = Math.trunc(fx2), y1 = Math.trunc(fy2);
        visit(x, y);
        if (x === x1 && y === y1) return;
        const dx = fx2 - fx1, dy = fy2 - fy1;
        const stepX = dx > 0 ? 1 : -1, stepY = dy > 0 ? 1 : -1;
        let tMaxX, tDeltaX, tMaxY, tDeltaY;
        if (dx !== 0) { tDeltaX = Math.abs(1 / dx); tMaxX = ((x + (stepX > 0 ? 1 : 0)) - fx1) / dx; }
        else { tDeltaX = tMaxX = Infinity; }
        if (dy !== 0) { tDeltaY = Math.abs(1 / dy); tMaxY = ((y + (stepY > 0 ? 1 : 0)) - fy1) / dy; }
        else { tDeltaY = tMaxY = Infinity; }
        for (let i = 0; i < 20000; i++) {
            if (x === x1 && y === y1) break;
            if (tMaxX < tMaxY) { x += stepX; tMaxX += tDeltaX; }
            else { y += stepY; tMaxY += tDeltaY; }
            visit(x, y);
        }
    }

    /** Unique tiles a polyline ([[lat, lon], ...]) crosses at `zoom`, as "x,y"-free
     *  numeric pairs [[x, y], ...] in first-crossed order. */
    function polylineTiles(points, zoom) {
        const seen = new Set();
        const out = [];
        const add = (x, y) => {
            const k = x * 4194304 + y; // 2^22 > tiles per axis at z21
            if (!seen.has(k)) { seen.add(k); out.push([x, y]); }
        };
        if (points.length === 1) { const t = latLonToTile(points[0][0], points[0][1], zoom); add(t.x, t.y); }
        for (let i = 1; i < points.length; i++) {
            segmentTiles(points[i - 1][0], points[i - 1][1], points[i][0], points[i][1], zoom, add);
        }
        return out;
    }

    /** The local tile grid covering a [S, W, N, E] box at `zoom`. */
    function tileGrid(bbox, zoom) {
        const nw = latLonToTile(bbox[2], bbox[1], zoom);
        const se = latLonToTile(bbox[0], bbox[3], zoom);
        return { x0: nw.x, y0: nw.y, w: se.x - nw.x + 1, h: se.y - nw.y + 1 };
    }

    function haversineM(lat1, lon1, lat2, lon2) {
        const r = Math.PI / 180;
        const dLat = (lat2 - lat1) * r, dLon = (lon2 - lon1) * r;
        const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * r) * Math.cos(lat2 * r) * Math.sin(dLon / 2) ** 2;
        return 2 * 6371008.8 * Math.asin(Math.min(1, Math.sqrt(a)));
    }

    // ── Encode (build side) ────────────────────────────────────────

    /**
     * graph = {
     *   area, bbox: [S, W, N, E], osmTimestamp?,
     *   nodes: [{lat, lon, flags}],
     *   edges: [{from, to, len, flags, way, geom: [[lat, lon], ...] (full, ends included)}],
     * }
     * Edges must be sorted by `from` (buildGraph does this).
     * Returns {bin: Uint8Array, manifest, ways: Uint8Array (the debug sidecar)}.
     */
    function encodeGraph(graph) {
        const N = graph.nodes.length, E = graph.edges.length;

        // Tile grids span every node, not just the requested bbox: the build
        // reads a buffered box, so edges can run a little past the area.
        let S = graph.bbox[0], W = graph.bbox[1], Nn = graph.bbox[2], Ee = graph.bbox[3];
        for (const nd of graph.nodes) {
            if (nd.lat < S) S = nd.lat; if (nd.lat > Nn) Nn = nd.lat;
            if (nd.lon < W) W = nd.lon; if (nd.lon > Ee) Ee = nd.lon;
        }
        for (const e of graph.edges) for (const [la, lo] of e.geom) {
            if (la < S) S = la; if (la > Nn) Nn = la; if (lo < W) W = lo; if (lo > Ee) Ee = lo;
        }
        const grids = {};
        for (const z of TILE_ZOOMS) grids[z] = tileGrid([S, W, Nn, Ee], z);
        if (grids[14].w * grids[14].h > 65536) throw new Error('z14 grid too large for Uint16 tile ids');

        const nodeLat = new Int32Array(N), nodeLon = new Int32Array(N), nodeFlags = new Uint8Array(N);
        graph.nodes.forEach((nd, i) => {
            nodeLat[i] = Math.round(nd.lat * MICRO);
            nodeLon[i] = Math.round(nd.lon * MICRO);
            nodeFlags[i] = nd.flags || 0;
        });

        const edgeFromD = new Uint32Array(E), edgeTo = new Uint32Array(E);
        const edgeLenDm = new Uint16Array(E), edgeFlags = new Uint16Array(E), edgeWay = new Uint32Array(E);
        const geomCount = new Uint8Array(E);
        const geom = [];
        const tileCount = { 14: new Uint8Array(E), 17: new Uint8Array(E) };
        const tiles = { 14: [], 17: [] };

        let prevFrom = 0;
        graph.edges.forEach((e, i) => {
            if (e.from < prevFrom) throw new Error('edges must be sorted by from-node');
            edgeFromD[i] = e.from - prevFrom; prevFrom = e.from;
            edgeTo[i] = e.to;
            const dm = Math.round(e.len * 10);
            if (dm > MAX_EDGE_DM) throw new Error(`edge ${i} is ${e.len.toFixed(0)} m, over the v2 limit`);
            edgeLenDm[i] = dm; edgeFlags[i] = e.flags; edgeWay[i] = e.way >>> 0;
            // Intermediate points as chained int16 microdegree deltas; a step
            // too long for int16 (~3.6 km of latitude) gets collinear filler points.
            const g0 = geom.length;
            let pLat = nodeLat[e.from], pLon = nodeLon[e.from];
            for (let k = 1; k < e.geom.length - 1; k++) {
                const qLat = Math.round(e.geom[k][0] * MICRO), qLon = Math.round(e.geom[k][1] * MICRO);
                const steps = Math.max(1, Math.ceil(Math.max(Math.abs(qLat - pLat), Math.abs(qLon - pLon)) / 32767));
                const bLat = pLat, bLon = pLon;
                for (let s = 1; s <= steps; s++) {
                    const iLat = s === steps ? qLat : bLat + Math.round((qLat - bLat) * s / steps);
                    const iLon = s === steps ? qLon : bLon + Math.round((qLon - bLon) * s / steps);
                    geom.push(iLat - pLat, iLon - pLon);
                    pLat = iLat; pLon = iLon;
                }
            }
            const gc = (geom.length - g0) / 2;
            if (gc > MAX_PER_EDGE) throw new Error(`edge ${i} has ${gc} geometry points, over the v2 limit`);
            geomCount[i] = gc;
            for (const z of TILE_ZOOMS) {
                const g = grids[z];
                const ts = polylineTiles(e.geom, z);
                if (ts.length > MAX_PER_EDGE) throw new Error(`edge ${i} crosses ${ts.length} z${z} tiles, over the v2 limit`);
                for (const [x, y] of ts) tiles[z].push((y - g.y0) * g.w + (x - g.x0));
                tileCount[z][i] = ts.length;
            }
        });
        // The last hop (last intermediate → to-node) may itself exceed int16;
        // that's fine — it isn't stored, the decoder ends on the to-node.

        const nodeLatD = new Int32Array(N), nodeLonD = new Int32Array(N);
        for (let i = 0; i < N; i++) {
            nodeLatD[i] = nodeLat[i] - (i ? nodeLat[i - 1] : 0);
            nodeLonD[i] = nodeLon[i] - (i ? nodeLon[i - 1] : 0);
        }

        const sections = [
            ['nodeLatD', nodeLatD], ['nodeLonD', nodeLonD], ['nodeFlags', nodeFlags],
            ['edgeFromD', edgeFromD], ['edgeTo', edgeTo], ['edgeLenDm', edgeLenDm],
            ['edgeFlags', edgeFlags],
            ['geomCount', geomCount], ['geomDelta', Int16Array.from(geom)],
            ['t14Count', tileCount[14]], ['t14', Uint16Array.from(tiles[14])],
            ['t17Count', tileCount[17]], ['t17', Uint32Array.from(tiles[17])],
        ];
        const table = [];
        let offset = 0;
        for (const [name, arr] of sections) {
            table.push({ name, type: arr.constructor.name, offset, count: arr.length });
            offset += arr.byteLength;
            offset = (offset + 3) & ~3;
        }
        const bin = new Uint8Array(offset);
        sections.forEach(([, arr], i) => bin.set(new Uint8Array(arr.buffer, arr.byteOffset, arr.byteLength), table[i].offset));

        const manifest = {
            format: 'ride-optimizer-graph', version: FORMAT_VERSION,
            area: graph.area, bbox: graph.bbox, osmTimestamp: graph.osmTimestamp || null,
            attribution: ATTRIBUTION,
            nodes: N, edges: E, geomPoints: geom.length / 2,
            tileGrids: grids, sections: table, bytes: offset,
        };
        return { bin, manifest, ways: new Uint8Array(edgeWay.buffer) };
    }

    // ── Decode (browser side) ──────────────────────────────────────

    const TYPES = { Int32Array, Uint8Array, Uint32Array, Float32Array, Uint16Array, Int16Array };

    function toArrayBuffer(buffer) {
        return buffer instanceof ArrayBuffer ? buffer : buffer.buffer.slice(buffer.byteOffset, buffer.byteOffset + buffer.byteLength);
    }

    /** Running sum of a delta-coded array, into a new array of type `Out`. */
    function prefixSum(d, Out) {
        const out = new Out(d.length);
        let acc = 0;
        for (let i = 0; i < d.length; i++) { acc += d[i]; out[i] = acc; }
        return out;
    }

    /** CSR offsets (Uint32[E+1]) from per-edge counts. */
    function offsetsFrom(counts) {
        const off = new Uint32Array(counts.length + 1);
        for (let i = 0; i < counts.length; i++) off[i + 1] = off[i] + counts[i];
        return off;
    }

    /**
     * Typed-array views over a graph.bin (ArrayBuffer or Uint8Array), plus the
     * absolute node/edge arrays and CSR offsets rebuilt from the v2 deltas and
     * counts. `ways` (optional) is the ways.bin debug sidecar.
     */
    function decodeGraph(buffer, manifest, ways) {
        if (manifest.format !== 'ride-optimizer-graph' || manifest.version !== FORMAT_VERSION) {
            throw new Error(`Unsupported graph package ${manifest.format} v${manifest.version}`);
        }
        const ab = toArrayBuffer(buffer);
        const s = {};
        for (const sec of manifest.sections) s[sec.name] = new TYPES[sec.type](ab, sec.offset, sec.count);
        const len = new Float32Array(manifest.edges);
        for (let i = 0; i < len.length; i++) len[i] = s.edgeLenDm[i] / 10;
        const g = new GraphStore({
            nodeLat: prefixSum(s.nodeLatD, Int32Array),
            nodeLon: prefixSum(s.nodeLonD, Int32Array),
            nodeFlags: s.nodeFlags,
            edgeFrom: prefixSum(s.edgeFromD, Uint32Array),
            edgeTo: s.edgeTo,
            edgeLen: len,
            edgeFlags: s.edgeFlags,
            geomOff: offsetsFrom(s.geomCount),
            geomDelta: s.geomDelta,
            t14Off: offsetsFrom(s.t14Count), t14: s.t14,
            t17Off: offsetsFrom(s.t17Count), t17: s.t17,
        }, manifest);
        if (ways) g.attachWays(ways);
        return g;
    }

    function GraphStore(s, manifest) {
        Object.assign(this, s);
        this.manifest = manifest;
        this.nodeCount = manifest.nodes;
        this.edgeCount = manifest.edges;
        if (!this.edgeWay) this.edgeWay = null; // attachWays() sets it from the debug sidecar
    }

    /** Attach the ways.bin debug sidecar (the OSM way id of each edge). */
    GraphStore.prototype.attachWays = function (ways) {
        const ab = toArrayBuffer(ways);
        if (ab.byteLength !== this.edgeCount * 4) throw new Error('ways.bin does not match this graph');
        this.edgeWay = new Uint32Array(ab);
    };

    GraphStore.prototype.mode = function (e) { return this.edgeFlags[e] & EDGE_MODE_MASK; };
    GraphStore.prototype.edgeClass = function (e) { return CLASSES[(this.edgeFlags[e] >> EDGE_CLASS_SHIFT) & 15]; };

    /** Full edge polyline [[lat, lon], ...], from-node to to-node. */
    GraphStore.prototype.edgeGeometry = function (e) {
        let lat = this.nodeLat[this.edgeFrom[e]], lon = this.nodeLon[this.edgeFrom[e]];
        const out = [[lat / MICRO, lon / MICRO]];
        for (let k = this.geomOff[e]; k < this.geomOff[e + 1]; k++) {
            lat += this.geomDelta[2 * k]; lon += this.geomDelta[2 * k + 1];
            out.push([lat / MICRO, lon / MICRO]);
        }
        const t = this.edgeTo[e];
        out.push([this.nodeLat[t] / MICRO, this.nodeLon[t] / MICRO]);
        return out;
    };

    /** Global [x, y] tiles edge `e` crosses at `zoom` (14 or 17). */
    GraphStore.prototype.edgeTiles = function (e, zoom) {
        const off = this['t' + zoom + 'Off'], ids = this['t' + zoom], g = this.manifest.tileGrids[zoom];
        const out = [];
        for (let k = off[e]; k < off[e + 1]; k++) out.push([g.x0 + ids[k] % g.w, g.y0 + Math.floor(ids[k] / g.w)]);
        return out;
    };

    /** tile → edges CSR index at `zoom`: {off: Uint32Array(cells+1), edges: Uint32Array}.
     *  `filter(e)` limits it to some edges (e.g. ride-only). */
    GraphStore.prototype.buildTileIndex = function (zoom, filter) {
        const off = this['t' + zoom + 'Off'], ids = this['t' + zoom], g = this.manifest.tileGrids[zoom];
        const cells = g.w * g.h;
        const counts = new Uint32Array(cells + 1);
        for (let e = 0; e < this.edgeCount; e++) {
            if (filter && !filter(e)) continue;
            for (let k = off[e]; k < off[e + 1]; k++) counts[ids[k] + 1]++;
        }
        for (let c = 0; c < cells; c++) counts[c + 1] += counts[c];
        const edges = new Uint32Array(counts[cells]);
        const fill = counts.slice(0, cells);
        for (let e = 0; e < this.edgeCount; e++) {
            if (filter && !filter(e)) continue;
            for (let k = off[e]; k < off[e + 1]; k++) edges[fill[ids[k]]++] = e;
        }
        return { zoom, grid: g, off: counts, edges };
    };

    /**
     * Roadless tiles at `zoom` inside `bbox` (default: the package's area):
     * tiles no usable edge crosses. Returned as [[y, x0, x1], ...] runs —
     * the same shape as /api/exploration/roadless-tiles' roadless_runs, so
     * Explore can consume it unchanged (M2, #647). `filter(e)` picks which
     * edges count as usable (default: every edge, ride or walk).
     */
    GraphStore.prototype.roadlessRuns = function (zoom, bbox, filter) {
        const off = this['t' + zoom + 'Off'], ids = this['t' + zoom], g = this.manifest.tileGrids[zoom];
        const used = new Uint8Array(g.w * g.h);
        for (let e = 0; e < this.edgeCount; e++) {
            if (filter && !filter(e)) continue;
            for (let k = off[e]; k < off[e + 1]; k++) used[ids[k]] = 1;
        }
        const b = tileGrid(bbox || this.manifest.bbox, zoom);
        const runs = [];
        for (let y = b.y0; y < b.y0 + b.h; y++) {
            let start = -1;
            for (let x = b.x0; x <= b.x0 + b.w; x++) {
                const inGrid = x < b.x0 + b.w && x >= g.x0 && x < g.x0 + g.w && y >= g.y0 && y < g.y0 + g.h;
                const roadless = x < b.x0 + b.w && (!inGrid || !used[(y - g.y0) * g.w + (x - g.x0)]);
                if (roadless && start < 0) start = x;
                if (!roadless && start >= 0) { runs.push([y, start, x - 1]); start = -1; }
            }
        }
        return runs;
    };

    /** Edge indices whose geometry bbox intersects [S, W, N, E] — a linear
     *  scan via the z14 tile index, good enough for the debug layer. */
    GraphStore.prototype.edgesInBox = function (bbox, index14) {
        const idx = index14 || this.buildTileIndex(14);
        const g = idx.grid, b = tileGrid(bbox, 14);
        const seen = new Uint8Array(this.edgeCount);
        const out = [];
        for (let y = Math.max(b.y0, g.y0); y < Math.min(b.y0 + b.h, g.y0 + g.h); y++) {
            for (let x = Math.max(b.x0, g.x0); x < Math.min(b.x0 + b.w, g.x0 + g.w); x++) {
                const c = (y - g.y0) * g.w + (x - g.x0);
                for (let k = idx.off[c]; k < idx.off[c + 1]; k++) {
                    const e = idx.edges[k];
                    if (!seen[e]) { seen[e] = 1; out.push(e); }
                }
            }
        }
        return out;
    };

    const api = {
        FORMAT_VERSION, ATTRIBUTION, MAX_EDGE_DM, MAX_PER_EDGE, MICRO, TILE_ZOOMS, CLASSES, SURFACE,
        MODE_RIDE, MODE_WALK, EDGE_MODE_MASK, EDGE_ONEWAY, EDGE_BUSY, EDGE_SURFACE_SHIFT,
        EDGE_BARRIER, EDGE_CLASS_SHIFT, EDGE_SIDEWALK, EDGE_MINOR_SERVICE,
        NODE_SIGNALS, NODE_STOP, NODE_BARRIER, NODE_CROSSING,
        latLonToTile, tileBounds, segmentTiles, polylineTiles, tileGrid, haversineM,
        encodeGraph, decodeGraph, GraphStore,
    };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.RouterGraph = api;
})(typeof self !== 'undefined' ? self : this);
