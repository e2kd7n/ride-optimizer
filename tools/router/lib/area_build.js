/**
 * Build one routing area's graph package (#646): OSM input → graph → format
 * v2 bytes. Shared by tools/router/build_graph.js (a local build) and
 * tools/router/publish.js (the dev box's build-and-upload loop).
 *
 * Input, by `source`:
 *   'geofabrik' (default)  the smallest Geofabrik extract covering the area,
 *                          read with the streaming PBF reader (./pbf.js)
 *   a path to an .osm.pbf  the same, from a file you already have
 *   'overpass'             one Overpass request (the M0 path): a dev-box
 *                          convenience for one-off areas, not for scheduled builds
 *
 * The build reads the area's box plus BUFFER_KM on every side, so routes
 * near the edge still have the roads just outside it. The manifest's bbox is
 * the area's own box.
 */
'use strict';

const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const F = require(path.join(__dirname, '..', '..', '..', 'static', 'js', 'router', 'graph-format.js'));
const { buildGraph } = require('./build');
const { readArea } = require('./pbf');
const { ensureExtract } = require('./extract');

const REPO = path.join(__dirname, '..', '..', '..');
const DEFAULT_CACHE = path.join(REPO, 'data', 'router', 'osm');
const BUFFER_KM = 1;
const OVERPASS_URL = process.env.OVERPASS_URL || 'https://overpass-api.de/api/interpreter';

/** [S, W, N, E] grown by `km` on every side. */
function bufferBbox([s, w, n, e], km) {
    const dLat = km / 111.32;
    const dLon = km / (111.32 * Math.cos(((s + n) / 2) * Math.PI / 180));
    return [s - dLat, w - dLon, n + dLat, e + dLon].map(v => Math.round(v * 1e6) / 1e6);
}

async function overpass(bbox, cacheDir, refresh, log) {
    const file = path.join(cacheDir, `overpass.${bbox.join('_')}.json`);
    if (!refresh && fs.existsSync(file)) {
        log(`Using cached Overpass download ${path.basename(file)}`);
        return JSON.parse(fs.readFileSync(file, 'utf8'));
    }
    const [s, w, n, e] = bbox;
    // Every highway way plus its nodes (with tags: signals, barriers).
    const query = `[out:json][timeout:300];way["highway"](${s},${w},${n},${e});(._;>;);out body qt;`;
    log(`Downloading OSM highways for ${bbox.join(',')} from ${OVERPASS_URL} (one request)…`);
    let text;
    // A busy server answers 429/502/504 straight away; back off as Overpass asks.
    for (let attempt = 0; ; attempt++) {
        const res = await fetch(OVERPASS_URL, {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'User-Agent': 'ride-optimizer-router-build/1.0' },
            body: 'data=' + encodeURIComponent(query),
        });
        if (res.ok) { text = await res.text(); break; }
        const body = (await res.text()).slice(0, 200);
        if (![429, 502, 503, 504].includes(res.status) || attempt >= 3) throw new Error(`Overpass HTTP ${res.status}: ${body}`);
        const wait = 30 * 2 ** attempt;
        log(`  HTTP ${res.status} (server busy) — retrying in ${wait} s`);
        await new Promise(r => setTimeout(r, wait * 1000));
    }
    fs.mkdirSync(cacheDir, { recursive: true });
    fs.writeFileSync(file + '.tmp', text);
    fs.renameSync(file + '.tmp', file);
    return JSON.parse(text);
}

/**
 * @param {{area: string, bbox: number[], source?: string, cacheDir?: string,
 *          refresh?: boolean, keepSidewalks?: boolean, dropMinorService?: boolean,
 *          definition?: object, log?: Function}} a
 * @returns {Promise<{bin: Uint8Array, ways: Uint8Array, manifest: object}>}
 *   manifest.sha256 is the hex SHA-256 of `bin`.
 */
async function buildArea(a) {
    const log = a.log || console.log;
    const cacheDir = path.resolve(a.cacheDir || DEFAULT_CACHE);
    const source = a.source || 'geofabrik';
    const readBox = bufferBbox(a.bbox, BUFFER_KM);
    const t0 = Date.now();

    let osm, input;
    if (source === 'overpass') {
        osm = await overpass(readBox, cacheDir, a.refresh, log);
        input = { source: 'overpass' };
    } else {
        let file = source, extract = null;
        if (source === 'geofabrik') ({ file, extract } = await ensureExtract(readBox, { cacheDir, refresh: a.refresh, log }));
        if (!fs.existsSync(file)) throw new Error(`no such .osm.pbf: ${file}`);
        log(`Reading ${path.basename(file)} for ${a.area} (${readBox.join(',')})…`);
        osm = readArea(file, { bbox: readBox });
        log(`  ${osm.stats.nodesRead.toLocaleString()} nodes read, ${osm.stats.nodesInBox.toLocaleString()} in the box; ` +
            `${osm.stats.waysKept.toLocaleString()} highway ways kept`);
        input = { source: extract ? 'geofabrik' : 'pbf', extract: extract && extract.id, file: path.basename(file), read: osm.stats };
    }
    const tRead = Date.now();

    const { graph, stats } = buildGraph(osm, {
        area: a.area, bbox: a.bbox, keepSidewalks: !!a.keepSidewalks, dropMinorService: !!a.dropMinorService,
    });
    const tBuilt = Date.now();
    const { bin, manifest, ways } = F.encodeGraph(graph);
    const tEncoded = Date.now();

    manifest.sha256 = crypto.createHash('sha256').update(bin).digest('hex');
    manifest.builtAt = new Date().toISOString().replace(/\.\d+Z$/, 'Z');
    if (a.definition) manifest.definition = a.definition;
    manifest.build = {
        input, bufferKm: BUFFER_KM, readBbox: readBox,
        keepSidewalks: !!a.keepSidewalks, dropMinorService: !!a.dropMinorService,
        stats,
        timingsMs: { read: tRead - t0, buildGraph: tBuilt - tRead, encode: tEncoded - tBuilt },
        peakRssMiB: Math.round(process.resourceUsage().maxRSS / 1024),
    };
    return { bin, ways, manifest };
}

module.exports = { buildArea, bufferBbox, BUFFER_KM };
