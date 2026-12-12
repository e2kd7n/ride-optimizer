/**
 * A small, dependency-free reader for OpenStreetMap .osm.pbf files (#646),
 * just enough to pull one area's highway ways and their nodes out of a
 * Geofabrik extract. It replaces the `osmium extract | tags-filter | cat`
 * step from ARCHITECTURE.md §4.1. osmium isn't readily installable on the
 * Windows dev box, and this keeps tools/router free of dependencies.
 *
 * One streaming pass, low memory:
 *   - node blocks: keep only the nodes inside the (buffered) bbox, in typed
 *     arrays (id, lat, lon), plus the tags of the few nodes that matter to
 *     routing (signals, stops, barriers, crossings);
 *   - way blocks: keep the ways `keepWay(tags)` accepts, cut into runs of
 *     in-bbox nodes (a way that leaves the box and comes back gives two
 *     runs, with no straight chord across the gap);
 *   - stop at the first relation block.
 * That relies on the file being sorted (nodes, then ways, then relations,
 * each by id), as Geofabrik extracts and osmium output are. An unsorted
 * file is refused.
 *
 * Output has the shape tools/router/lib/build.js reads from Overpass:
 *   {elements: [{type:'node', id, lat, lon, tags?}, {type:'way', id, nodes, tags}],
 *    osm3s: {timestamp_osm_base}}
 *
 * Format reference: https://wiki.openstreetmap.org/wiki/PBF_Format
 */
'use strict';

const fs = require('fs');
const zlib = require('zlib');

const SUPPORTED_FEATURES = new Set(['OsmSchema-V0.6', 'DenseNodes']);

// ── Protobuf wire decoding ─────────────────────────────────────────

/** A cursor over protobuf bytes. Varints decode to Numbers: exact up to
 *  2^53, which covers every OSM id and coordinate. */
class Pb {
    constructor(buf, start = 0, end = buf.length) { this.buf = buf; this.pos = start; this.end = end; }

    more() { return this.pos < this.end; }

    varint() {
        const buf = this.buf;
        let b = buf[this.pos++];
        if (b < 0x80) return b;
        let v = b & 0x7f, mul = 128;
        for (;;) {
            b = buf[this.pos++];
            v += (b & 0x7f) * mul;
            if (b < 0x80) return v;
            mul *= 128;
        }
    }

    svarint() { const n = this.varint(); return n % 2 === 0 ? n / 2 : -(n + 1) / 2; }

    /** Next field: returns [fieldNumber, wireType]. */
    key() { const k = this.varint(); return [Math.floor(k / 8), k & 7]; }

    /** Length-delimited payload: returns [start, end] and moves past it. */
    bytes() { const len = this.varint(); const s = this.pos; this.pos += len; return [s, s + len]; }

    skip(wire) {
        if (wire === 0) this.varint();
        else if (wire === 1) this.pos += 8;
        else if (wire === 2) this.bytes();
        else if (wire === 5) this.pos += 4;
        else throw new Error(`unsupported protobuf wire type ${wire}`);
    }

    sub([s, e]) { return new Pb(this.buf, s, e); }

    /** A packed repeated varint field, as an array. */
    packed(range, signed, delta) {
        const p = this.sub(range), out = [];
        let acc = 0;
        while (p.more()) {
            const v = signed ? p.svarint() : p.varint();
            if (delta) { acc += v; out.push(acc); } else out.push(v);
        }
        return out;
    }

    str([s, e]) { return this.buf.toString('utf8', s, e); }
}

// ── File framing ───────────────────────────────────────────────────

function readExactly(fd, len) {
    const buf = Buffer.allocUnsafe(len);
    let got = 0;
    while (got < len) {
        const n = fs.readSync(fd, buf, got, len - got, null);
        if (n === 0) {
            if (got === 0) return null;
            throw new Error('truncated .osm.pbf');
        }
        got += n;
    }
    return buf;
}

/** Yields {type, data} per file block, data being the decompressed bytes. */
function* blocks(file) {
    const fd = fs.openSync(file, 'r');
    try {
        for (;;) {
            const lenBuf = readExactly(fd, 4);
            if (!lenBuf) return;
            const header = new Pb(readExactly(fd, lenBuf.readUInt32BE(0)));
            let type = null, datasize = 0;
            while (header.more()) {
                const [f, w] = header.key();
                if (f === 1) type = header.str(header.bytes());
                else if (f === 3) datasize = header.varint();
                else header.skip(w);
            }
            const blob = new Pb(readExactly(fd, datasize));
            let data = null;
            while (blob.more()) {
                const [f, w] = blob.key();
                if (f === 1) { const r = blob.bytes(); data = blob.buf.subarray(r[0], r[1]); }
                else if (f === 3) { const r = blob.bytes(); data = zlib.inflateSync(blob.buf.subarray(r[0], r[1])); }
                else if (f === 4 || f === 6 || f === 7) throw new Error('only raw and zlib .osm.pbf blobs are supported');
                else blob.skip(w);
            }
            yield { type, data };
        }
    } finally {
        fs.closeSync(fd);
    }
}

// ── Header ─────────────────────────────────────────────────────────

function parseHeader(data) {
    const p = new Pb(data);
    const out = { requiredFeatures: [], optionalFeatures: [], replicationTimestamp: null };
    while (p.more()) {
        const [f, w] = p.key();
        if (f === 4) out.requiredFeatures.push(p.str(p.bytes()));
        else if (f === 5) out.optionalFeatures.push(p.str(p.bytes()));
        else if (f === 32) out.replicationTimestamp = p.varint();
        else p.skip(w);
    }
    return out;
}

// ── Data blocks ────────────────────────────────────────────────────

/** Growable typed arrays of the in-bbox nodes, ids ascending. */
class NodeStore {
    constructor() { this.n = 0; this.cap = 1 << 16; this.alloc(); this.tags = new Map(); }
    alloc() {
        const ids = new Float64Array(this.cap), lat = new Int32Array(this.cap), lon = new Int32Array(this.cap);
        if (this.ids) { ids.set(this.ids); lat.set(this.lat); lon.set(this.lon); }
        this.ids = ids; this.lat = lat; this.lon = lon;
    }
    push(id, lat7, lon7) {
        if (this.n === this.cap) { this.cap *= 2; this.alloc(); }
        if (this.n && id <= this.ids[this.n - 1]) throw new Error('.osm.pbf nodes are not sorted by id (sort it with `osmium sort`)');
        this.ids[this.n] = id; this.lat[this.n] = lat7; this.lon[this.n] = lon7; this.n++;
    }
    find(id) {
        let lo = 0, hi = this.n - 1;
        while (lo <= hi) {
            const mid = (lo + hi) >>> 1, v = this.ids[mid];
            if (v === id) return mid;
            if (v < id) lo = mid + 1; else hi = mid - 1;
        }
        return -1;
    }
}

// Node tags worth keeping: the ones access_model.nodeFlags() reads.
const NODE_TAG_KEYS = new Set(['highway', 'barrier', 'crossing']);

/** The block's string table, decoded lazily (most strings are never read). */
function stringTable(p, range) {
    const t = p.sub(range), offs = [];
    while (t.more()) {
        const [f, w] = t.key();
        if (f === 1) offs.push(t.bytes()); else t.skip(w);
    }
    const cache = new Array(offs.length);
    return {
        get: (i) => cache[i] ?? (cache[i] = p.str(offs[i])),
        indexOf(s) { for (let i = 0; i < offs.length; i++) if (this.get(i) === s) return i; return -1; },
    };
}

/**
 * Read the highway ways (or whatever `keepWay` accepts) inside `bbox` from a
 * sorted .osm.pbf.
 * @param {string} file
 * @param {{bbox: number[], keepWay?: (tags: object) => boolean, onProgress?: (s: object) => void}} opts
 *   bbox is [S, W, N, E] in degrees: pass the area's box plus its buffer.
 */
function readArea(file, opts) {
    const [S, W, N, E] = opts.bbox;
    const s7 = Math.round(S * 1e7), w7 = Math.round(W * 1e7), n7 = Math.round(N * 1e7), e7 = Math.round(E * 1e7);
    const keepWay = opts.keepWay || ((tags) => tags.highway !== undefined);
    const nodes = new NodeStore();
    const ways = [];
    const stats = { blocks: 0, nodesRead: 0, nodesInBox: 0, waysRead: 0, waysKept: 0, wayRuns: 0 };
    let header = null, phase = 0; // 0 nodes, 1 ways, 2 relations

    const inBox = (lat7, lon7) => lat7 >= s7 && lat7 <= n7 && lon7 >= w7 && lon7 <= e7;
    const tagsFrom = (st, keys, vals) => {
        const t = {};
        for (let i = 0; i < keys.length; i++) t[st.get(keys[i])] = st.get(vals[i]);
        return t;
    };
    const advance = (to, what) => {
        if (to < phase) throw new Error(`.osm.pbf is not sorted (${what} after a later type); sort it with \`osmium sort\``);
        phase = to;
    };

    for (const { type, data } of blocks(file)) {
        if (type === 'OSMHeader') {
            header = parseHeader(data);
            const missing = header.requiredFeatures.filter(f => !SUPPORTED_FEATURES.has(f));
            if (missing.length) throw new Error(`.osm.pbf needs unsupported features: ${missing.join(', ')}`);
            continue;
        }
        if (type !== 'OSMData') continue;
        stats.blocks++;

        const p = new Pb(data);
        let stRange = null, gran = 100, latOff = 0, lonOff = 0;
        const groups = [];
        while (p.more()) {
            const [f, w] = p.key();
            if (f === 1) stRange = p.bytes();
            else if (f === 2) groups.push(p.bytes());
            else if (f === 17) gran = p.varint();
            else if (f === 19) latOff = p.varint();
            else if (f === 20) lonOff = p.varint();
            else p.skip(w);
        }
        const st = stringTable(p, stRange);
        // Coordinates in 1e-7 degrees (OSM's own precision).
        const to7 = (off, v) => Math.round((off + gran * v) / 100);
        let highwayKey = -2;

        for (const g of groups) {
            const gp = p.sub(g);
            while (gp.more()) {
                const [f, w] = gp.key();
                if (f === 2) { // DenseNodes
                    advance(0, 'nodes');
                    const dp = gp.sub(gp.bytes());
                    let ids = null, lats = null, lons = null, kv = null;
                    while (dp.more()) {
                        const [df, dw] = dp.key();
                        if (df === 1) ids = dp.packed(dp.bytes(), true, true);
                        else if (df === 8) lats = dp.packed(dp.bytes(), true, true);
                        else if (df === 9) lons = dp.packed(dp.bytes(), true, true);
                        else if (df === 10) kv = dp.packed(dp.bytes(), false, false);
                        else dp.skip(dw);
                    }
                    if (!ids) continue;
                    let k = 0;
                    for (let i = 0; i < ids.length; i++) {
                        const lat7 = to7(latOff, lats[i]), lon7 = to7(lonOff, lons[i]);
                        const keep = inBox(lat7, lon7);
                        if (keep) nodes.push(ids[i], lat7, lon7);
                        // keys_vals: k v k v ... 0 per node (0 alone if untagged)
                        let tags = null;
                        if (kv) {
                            while (k < kv.length && kv[k] !== 0) {
                                if (keep) {
                                    const key = st.get(kv[k]);
                                    if (NODE_TAG_KEYS.has(key)) (tags || (tags = {}))[key] = st.get(kv[k + 1]);
                                }
                                k += 2;
                            }
                            k++;
                        }
                        if (tags) nodes.tags.set(ids[i], tags);
                    }
                    stats.nodesRead += ids.length;
                } else if (f === 1) { // a plain (non-dense) Node
                    advance(0, 'nodes');
                    const np = gp.sub(gp.bytes());
                    let id = 0, lat = 0, lon = 0, keys = [], vals = [];
                    while (np.more()) {
                        const [nf, nw] = np.key();
                        if (nf === 1) id = np.svarint();
                        else if (nf === 2) keys = np.packed(np.bytes(), false, false);
                        else if (nf === 3) vals = np.packed(np.bytes(), false, false);
                        else if (nf === 8) lat = np.svarint();
                        else if (nf === 9) lon = np.svarint();
                        else np.skip(nw);
                    }
                    const lat7 = to7(latOff, lat), lon7 = to7(lonOff, lon);
                    stats.nodesRead++;
                    if (!inBox(lat7, lon7)) continue;
                    nodes.push(id, lat7, lon7);
                    const all = tagsFrom(st, keys, vals), tags = {};
                    let any = false;
                    for (const key of NODE_TAG_KEYS) if (all[key] !== undefined) { tags[key] = all[key]; any = true; }
                    if (any) nodes.tags.set(id, tags);
                } else if (f === 3) { // Way
                    advance(1, 'ways');
                    stats.waysRead++;
                    if (highwayKey === -2) highwayKey = st.indexOf('highway');
                    const wp = gp.sub(gp.bytes());
                    let id = 0, keys = null, vals = null, refs = null;
                    while (wp.more()) {
                        const [wf, ww] = wp.key();
                        if (wf === 1) id = wp.varint();
                        else if (wf === 2) {
                            keys = wp.packed(wp.bytes(), false, false);
                            // Cheap pre-filter for the default keepWay: no highway key, no interest.
                            if (!opts.keepWay && !keys.includes(highwayKey)) break;
                        } else if (wf === 3) vals = wp.packed(wp.bytes(), false, false);
                        else if (wf === 8) refs = wp.packed(wp.bytes(), true, true);
                        else wp.skip(ww);
                    }
                    if (!keys || !refs) continue;
                    const tags = tagsFrom(st, keys, vals);
                    if (!keepWay(tags)) continue;
                    // Cut into runs of nodes inside the box.
                    let run = [], kept = false;
                    const flush = () => {
                        if (run.length >= 2) { ways.push({ type: 'way', id, nodes: run, tags }); stats.wayRuns++; kept = true; }
                        run = [];
                    };
                    for (const ref of refs) {
                        if (nodes.find(ref) >= 0) run.push(ref); else flush();
                    }
                    flush();
                    if (kept) stats.waysKept++;
                } else if (f === 4) { // Relation: every way has been read
                    advance(2, 'relations');
                    gp.skip(w);
                } else gp.skip(w);
            }
        }
        if (opts.onProgress && stats.blocks % 500 === 0) opts.onProgress(stats);
        if (phase === 2) break;
    }
    if (!header) throw new Error('not an .osm.pbf file (no OSMHeader block)');
    stats.nodesInBox = nodes.n;

    // Only the nodes the kept ways use go out.
    const used = new Set();
    for (const w of ways) for (const id of w.nodes) used.add(id);
    const elements = [];
    for (const id of used) {
        const i = nodes.find(id);
        const el = { type: 'node', id, lat: nodes.lat[i] / 1e7, lon: nodes.lon[i] / 1e7 };
        const t = nodes.tags.get(id);
        if (t) el.tags = t;
        elements.push(el);
    }
    for (const w of ways) elements.push(w);
    const ts = header.replicationTimestamp;
    return {
        elements,
        osm3s: { timestamp_osm_base: ts ? new Date(ts * 1000).toISOString().replace('.000Z', 'Z') : null },
        stats,
    };
}

module.exports = { readArea, Pb, blocks, parseHeader };
