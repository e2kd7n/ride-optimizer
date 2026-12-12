#!/usr/bin/env node
/**
 * Own router (#646): the dev box's side of the graph pipeline. It reads the
 * rider's routing areas from the Pi, builds the packages that are missing,
 * stale or old, and uploads them. The Pi only stores and serves them; the
 * graph is never built on the Pi (ARCHITECTURE.md R4) and never published
 * anywhere public (ODbL, #653).
 *
 * usage (Node 24; --use-system-ca makes Node trust the front door's Caddy
 * CA, which is in the Windows certificate store):
 *   node --use-system-ca tools/router/publish.js [list]
 *   node --use-system-ca tools/router/publish.js add <id> --bbox S,W,N,E [--name "North side"]
 *   node --use-system-ca tools/router/publish.js remove <id>
 *   node --use-system-ca tools/router/publish.js build [<id> ...] [--force] [--dry-run]
 *        [--max-age-days 28] [--source geofabrik|overpass|<file.osm.pbf>] [--refresh]
 *
 * `build` with no ids considers every area and rebuilds one when it has no
 * package, its box changed since the last build, or its OSM data is older
 * than --max-age-days. It is what the monthly scheduled task runs (see
 * tools/router/README.md).
 *
 * Settings, from the environment or the repo's .env:
 *   ROUTER_SERVER        default https://ride.local
 *   ROUTER_UPLOAD_TOKEN  the same value as in the Pi's .env (needed to upload or edit areas)
 */
'use strict';

const fs = require('fs');
const path = require('path');
const zlib = require('zlib');
const { buildArea } = require('./lib/area_build');
const { printSummary } = require('./build_graph');

const REPO = path.join(__dirname, '..', '..');

function loadDotenv(file) {
    const out = {};
    if (!fs.existsSync(file)) return out;
    for (const line of fs.readFileSync(file, 'utf8').split(/\r?\n/)) {
        const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$/);
        if (m) out[m[1]] = m[2].replace(/^(['"])(.*)\1$/, '$2');
    }
    return out;
}

function parseArgs(argv) {
    const a = { cmd: 'list', ids: [], force: false, dryRun: false, maxAgeDays: 28, source: 'geofabrik', refresh: false };
    let i = 0;
    if (argv[0] && !argv[0].startsWith('--')) a.cmd = argv[i++];
    for (; i < argv.length; i++) {
        const k = argv[i];
        if (k === '--bbox') a.bbox = argv[++i].split(',').map(Number);
        else if (k === '--name') a.name = argv[++i];
        else if (k === '--force') a.force = true;
        else if (k === '--dry-run') a.dryRun = true;
        else if (k === '--max-age-days') a.maxAgeDays = Number(argv[++i]);
        else if (k === '--source') a.source = argv[++i];
        else if (k === '--refresh') a.refresh = true;
        else if (k === '--server') a.server = argv[++i];
        else if (k.startsWith('--')) throw new Error(`unknown option ${k}`);
        else a.ids.push(k);
    }
    return a;
}

class Pi {
    constructor(server, token) { this.server = server.replace(/\/+$/, ''); this.token = token; }

    async call(method, url, body, { auth = false, form = false } = {}) {
        const headers = { Accept: 'application/json' };
        if (auth) {
            if (!this.token) throw new Error('ROUTER_UPLOAD_TOKEN is not set (environment or .env)');
            headers.Authorization = `Bearer ${this.token}`;
        }
        if (body && !form) headers['Content-Type'] = 'application/json';
        let res;
        try {
            res = await fetch(this.server + url, { method, headers, body: form ? body : body && JSON.stringify(body) });
        } catch (err) {
            const code = err.cause && err.cause.code;
            if (code && /CERT|SELF_SIGNED|ISSUER/.test(code)) {
                throw new Error(`${this.server}: TLS certificate not trusted (${code}). Run node with --use-system-ca ` +
                    '(the front door CA is in the Windows store) or set NODE_EXTRA_CA_CERTS.');
            }
            throw new Error(`${method} ${this.server}${url}: ${err.message}${code ? ` (${code})` : ''}`);
        }
        const text = await res.text();
        let json = null;
        try { json = JSON.parse(text); } catch { /* not JSON */ }
        if (!res.ok) throw new Error(`${method} ${url}: HTTP ${res.status} ${(json && json.message) || text.slice(0, 200)}`);
        return json;
    }

    areas() { return this.call('GET', '/api/router/areas'); }
    add(id, name, bbox) { return this.call('POST', '/api/router/areas', { id, name, bbox }, { auth: true }); }
    remove(id) { return this.call('DELETE', `/api/router/areas/${encodeURIComponent(id)}`, null, { auth: true }); }

    upload(id, bin, manifest, ways) {
        const fd = new FormData();
        fd.append('graph', new Blob([zlib.gzipSync(bin, { level: 9 })]), 'graph.bin.gz');
        fd.append('manifest', new Blob([JSON.stringify(manifest)], { type: 'application/json' }), 'manifest.json');
        if (ways) fd.append('ways', new Blob([zlib.gzipSync(ways, { level: 9 })]), 'ways.bin.gz');
        return this.call('PUT', `/api/router/area/${encodeURIComponent(id)}/package`, fd, { auth: true, form: true });
    }
}

const daysSince = (iso) => (iso ? (Date.now() - Date.parse(iso)) / 86400000 : Infinity);

/** Why an area needs a build, or null if its package is fine. */
function buildReason(area, maxAgeDays) {
    if (area.status === 'missing') return 'no package yet';
    if (area.status === 'stale') return 'area was moved or resized';
    const m = area.package.manifest || {};
    const age = daysSince(m.osmTimestamp || area.package.installed_at);
    if (age > maxAgeDays) return `OSM data is ${age.toFixed(0)} days old`;
    return null;
}

function printAreas(list) {
    if (!list.areas.length) {
        console.log('No routing areas defined. Add one with: publish.js add <id> --bbox S,W,N,E');
        return;
    }
    for (const a of list.areas) {
        const e = a.estimate;
        const pkg = a.package
            ? `${a.status}, ${(a.package.gzip_bytes / 1048576).toFixed(2)} MiB, OSM ${a.package.manifest.osmTimestamp || '?'}`
            : a.status;
        console.log(`${a.id.padEnd(24)} ${a.name}  [${a.bbox.join(',')}]  ${e.area_km2} km² (~${e.gzip_mib} MiB, ${e.guidance})  package: ${pkg}`);
    }
    if (!list.upload_configured) console.log('\nNote: the server has no ROUTER_UPLOAD_TOKEN set, so uploads will be refused.');
}

async function main() {
    const a = parseArgs(process.argv.slice(2));
    const env = { ...loadDotenv(path.join(REPO, '.env')), ...process.env };
    const pi = new Pi(a.server || env.ROUTER_SERVER || 'https://ride.local', env.ROUTER_UPLOAD_TOKEN);

    if (a.cmd === 'list') return printAreas(await pi.areas());
    if (a.cmd === 'add') {
        if (a.ids.length !== 1 || !a.bbox) throw new Error('usage: publish.js add <id> --bbox S,W,N,E [--name ...]');
        const r = await pi.add(a.ids[0], a.name, a.bbox);
        console.log(`Added ${r.area.id}: ${r.area.estimate.area_km2} km², ~${r.area.estimate.gzip_mib} MiB. ${r.area.estimate.message}`);
        return;
    }
    if (a.cmd === 'remove') {
        if (a.ids.length !== 1) throw new Error('usage: publish.js remove <id>');
        await pi.remove(a.ids[0]);
        console.log(`Removed ${a.ids[0]}`);
        return;
    }
    if (a.cmd !== 'build') throw new Error(`unknown command ${a.cmd} (list | add | remove | build)`);

    const list = await pi.areas();
    const known = new Set(list.areas.map(x => x.id));
    for (const id of a.ids) if (!known.has(id)) throw new Error(`no routing area "${id}" on ${pi.server}`);
    const todo = list.areas.filter(x => !a.ids.length || a.ids.includes(x.id));
    let failed = 0, built = 0;
    for (const area of todo) {
        const reason = a.force ? 'forced' : buildReason(area, a.maxAgeDays);
        if (!reason) { console.log(`${area.id}: up to date`); continue; }
        console.log(`${area.id}: building (${reason})`);
        if (a.dryRun) continue;
        try {
            const { bin, ways, manifest } = await buildArea({
                area: area.id, bbox: area.bbox, source: a.source, refresh: a.refresh,
                definition: { hash: area.definition_hash, bbox: area.bbox },
            });
            printSummary(manifest);
            const r = await pi.upload(area.id, bin, manifest, ways);
            console.log(`  uploaded: ${r.area.status}, ${(r.area.package.gzip_bytes / 1048576).toFixed(2)} MiB gzipped → ${r.area.package.url}`);
            built++;
        } catch (err) {
            failed++;
            console.error(`  ${area.id} failed: ${err.message}`);
        }
    }
    console.log(`Done: ${built} built and uploaded, ${failed} failed, ${todo.length - built - failed} unchanged.`);
    if (failed) process.exitCode = 1;
}

if (require.main === module) {
    console.log(`[${new Date().toISOString()}] publish.js ${process.argv.slice(2).join(' ')}`);
    main().catch((err) => { console.error(err.message || err); process.exit(1); });
}

module.exports = { buildReason, parseArgs };
