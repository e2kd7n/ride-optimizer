/**
 * Geofabrik extracts for the router build (#646): pick the smallest extract
 * that covers an area, download it once, verify it, and reuse it.
 *
 * Geofabrik publishes an index of every extract with its boundary polygon
 * (https://download.geofabrik.de/index-v1.json). An extract covers the area
 * when every corner of the area's buffered box is inside its polygon. Of
 * those, the one with the smallest polygon bbox is taken: Illinois for the
 * Chicago areas, a bigger region for an area that straddles a state line.
 *
 * Downloads go to data/router/osm/ (gitignored) and are refreshed when older
 * than MAX_AGE_DAYS. Geofabrik rebuilds them daily, and the router build runs
 * monthly. Each one is checked against Geofabrik's .md5 file.
 */
'use strict';

const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const { Readable } = require('stream');
const { pipeline } = require('stream/promises');

const INDEX_URL = process.env.GEOFABRIK_INDEX_URL || 'https://download.geofabrik.de/index-v1.json';
const USER_AGENT = 'ride-optimizer-router-build/1.0 (+https://github.com/e2kd7n/ride-optimizer)';
const INDEX_MAX_AGE_DAYS = 30;
const MAX_AGE_DAYS = 7;

const ageDays = (file) => (Date.now() - fs.statSync(file).mtimeMs) / 86400000;

/** Even-odd point-in-polygon over a GeoJSON Polygon's rings (holes included). */
function inPolygon(lon, lat, rings) {
    let inside = false;
    for (const ring of rings) {
        for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
            const [xi, yi] = ring[i], [xj, yj] = ring[j];
            if ((yi > lat) !== (yj > lat) && lon < (xj - xi) * (lat - yi) / (yj - yi) + xi) inside = !inside;
        }
    }
    return inside;
}

function inGeometry(lon, lat, geom) {
    if (!geom) return false;
    if (geom.type === 'Polygon') return inPolygon(lon, lat, geom.coordinates);
    if (geom.type === 'MultiPolygon') return geom.coordinates.some(p => inPolygon(lon, lat, p));
    return false;
}

function geometryBboxArea(geom) {
    let w = Infinity, s = Infinity, e = -Infinity, n = -Infinity;
    const polys = geom.type === 'Polygon' ? [geom.coordinates] : geom.coordinates;
    for (const poly of polys) for (const [x, y] of poly[0]) {
        if (x < w) w = x; if (x > e) e = x; if (y < s) s = y; if (y > n) n = y;
    }
    return (e - w) * (n - s);
}

/**
 * The smallest extract in a Geofabrik index (parsed GeoJSON) whose polygon
 * holds every corner and the centre of `bbox` ([S, W, N, E]). Returns
 * {id, name, pbf, md5} or null.
 */
function pickExtract(index, bbox) {
    const [S, W, N, E] = bbox;
    const probes = [[W, S], [W, N], [E, S], [E, N], [(W + E) / 2, (S + N) / 2]];
    let best = null;
    for (const f of index.features || []) {
        const urls = f.properties && f.properties.urls;
        if (!urls || !urls.pbf || !f.geometry) continue;
        if (!probes.every(([x, y]) => inGeometry(x, y, f.geometry))) continue;
        const size = geometryBboxArea(f.geometry);
        if (!best || size < best.size) best = { size, id: f.properties.id, name: f.properties.name, pbf: urls.pbf };
    }
    return best && { id: best.id, name: best.name, pbf: best.pbf, md5: best.pbf + '.md5' };
}

async function download(url, file) {
    const res = await fetch(url, { headers: { 'User-Agent': USER_AGENT } });
    if (!res.ok) throw new Error(`GET ${url}: HTTP ${res.status}`);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const tmp = file + '.part';
    await pipeline(Readable.fromWeb(res.body), fs.createWriteStream(tmp));
    fs.renameSync(tmp, file);
}

async function md5Of(file) {
    const h = crypto.createHash('md5');
    await pipeline(fs.createReadStream(file), h);
    return h.digest('hex');
}

/** The Geofabrik index, from cache when it's recent enough. */
async function loadIndex(cacheDir, log) {
    const file = path.join(cacheDir, 'geofabrik-index-v1.json');
    if (!fs.existsSync(file) || ageDays(file) > INDEX_MAX_AGE_DAYS) {
        log(`Downloading the Geofabrik extract index (${INDEX_URL})…`);
        await download(INDEX_URL, file);
    }
    return JSON.parse(fs.readFileSync(file, 'utf8'));
}

/**
 * Make sure a current extract covering `bbox` is on disk and return its
 * path, plus the extract's id. `refresh` forces a fresh download.
 */
async function ensureExtract(bbox, { cacheDir, refresh = false, log = console.log } = {}) {
    const ex = pickExtract(await loadIndex(cacheDir, log), bbox);
    if (!ex) throw new Error(`No Geofabrik extract covers ${bbox.join(',')}; pass --pbf <file>`);
    const file = path.join(cacheDir, path.basename(new URL(ex.pbf).pathname));
    if (!refresh && fs.existsSync(file) && ageDays(file) <= MAX_AGE_DAYS) {
        log(`Using ${ex.name} extract ${path.basename(file)} (${ageDays(file).toFixed(1)} days old)`);
        return { file, extract: ex };
    }
    log(`Downloading the ${ex.name} extract (${ex.pbf})…`);
    const t0 = Date.now();
    const md5Res = await fetch(ex.md5, { headers: { 'User-Agent': USER_AGENT } });
    const expected = md5Res.ok ? (await md5Res.text()).trim().split(/\s+/)[0] : null;
    await download(ex.pbf, file + '.new');
    if (expected) {
        const got = await md5Of(file + '.new');
        if (got !== expected) { fs.rmSync(file + '.new', { force: true }); throw new Error(`${ex.pbf}: MD5 mismatch`); }
    }
    fs.renameSync(file + '.new', file);
    log(`  ${(fs.statSync(file).size / 1048576).toFixed(0)} MiB in ${((Date.now() - t0) / 1000).toFixed(0)} s${expected ? ', MD5 verified' : ''}`);
    return { file, extract: ex };
}

module.exports = { pickExtract, inGeometry, ensureExtract, loadIndex };
