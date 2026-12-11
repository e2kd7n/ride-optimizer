#!/usr/bin/env node
/**
 * Own router M0 spike (#645): build a routable street + path graph for one
 * area and write it as a graph package (graph.bin + manifest.json).
 *
 * Runs on a dev box — never on the Pi (ARCHITECTURE.md R4). One polite
 * Overpass request per area, cached; re-runs build from the cache.
 *
 * usage:
 *   node tools/router/build_graph.js [--area chicago-north] [--bbox S,W,N,E]
 *        [--out static/router-debug/<area>] [--cache data/router/osm]
 *        [--keep-sidewalks] [--drop-minor-service] [--refresh]
 *
 * Defaults to the north Chicago / North Shore spike area. The OSM download
 * (data/router/osm/) and the built package (static/router-debug/) are both
 * gitignored. The package under static/router-debug/ is what the Explore
 * debug layer draws: open /explore.html?router_debug=<area> on a dev server.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const zlib = require('zlib');
const F = require(path.join(__dirname, '..', '..', 'static', 'js', 'router', 'graph-format.js'));
const { buildGraph } = require('./lib/build');

const REPO = path.join(__dirname, '..', '..');
const AREAS = {
    // Edgewater/Rogers Park up through the North Shore past Lake–Cook Road,
    // west to O'Hare's edge: covers every explore_benchmark scenario and
    // the Lake–Cook county-line cut-throughs, plus some lake for roadless.
    'chicago-north': [41.92, -87.93, 42.20, -87.62],
};
const OVERPASS_URL = process.env.OVERPASS_URL || 'https://overpass-api.de/api/interpreter';

function parseArgs(argv) {
    const a = { area: 'chicago-north', keepSidewalks: false, dropMinorService: false, refresh: false };
    for (let i = 0; i < argv.length; i++) {
        const k = argv[i];
        if (k === '--area') a.area = argv[++i];
        else if (k === '--bbox') a.bbox = argv[++i].split(',').map(Number);
        else if (k === '--out') a.out = argv[++i];
        else if (k === '--cache') a.cache = argv[++i];
        else if (k === '--keep-sidewalks') a.keepSidewalks = true;
        else if (k === '--drop-minor-service') a.dropMinorService = true;
        else if (k === '--refresh') a.refresh = true;
        else throw new Error(`unknown argument ${k}`);
    }
    a.bbox = a.bbox || AREAS[a.area];
    if (!a.bbox || a.bbox.length !== 4 || a.bbox.some(Number.isNaN)) throw new Error('need --bbox S,W,N,E for a new area');
    a.cache = path.resolve(a.cache || path.join(REPO, 'data', 'router', 'osm'));
    a.out = path.resolve(a.out || path.join(REPO, 'static', 'router-debug', a.area + (a.keepSidewalks ? '-sidewalks' : '') + (a.dropMinorService ? '-nominor' : '')));
    return a;
}

async function download(bbox, file) {
    const [s, w, n, e] = bbox;
    // Every highway way plus its nodes (with tags: signals, barriers). All
    // filtering happens locally, so one download serves every build variant.
    // Default maxsize (512 MiB): asking for more makes busy servers refuse
    // the request outright.
    const query = `[out:json][timeout:300];way["highway"](${s},${w},${n},${e});(._;>;);out body qt;`;
    console.log(`Downloading OSM highways for ${bbox.join(',')} from ${OVERPASS_URL} (one request)…`);
    const t0 = Date.now();
    let text;
    // A busy server answers 429/502/504 straight away; back off and retry
    // as Overpass asks (30 s, 60 s, 120 s), then give up.
    for (let attempt = 0; ; attempt++) {
        const res = await fetch(OVERPASS_URL, {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'User-Agent': 'ride-optimizer-router-spike/0.1' },
            body: 'data=' + encodeURIComponent(query),
        });
        if (res.ok) { text = await res.text(); break; }
        const body = (await res.text()).slice(0, 200);
        if (![429, 502, 503, 504].includes(res.status) || attempt >= 3) throw new Error(`Overpass HTTP ${res.status}: ${body}`);
        const wait = 30 * 2 ** attempt;
        console.log(`  HTTP ${res.status} (server busy) — retrying in ${wait} s`);
        await new Promise(r => setTimeout(r, wait * 1000));
    }
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file + '.tmp', text);
    fs.renameSync(file + '.tmp', file);
    console.log(`  ${(text.length / 1e6).toFixed(1)} MB in ${((Date.now() - t0) / 1000).toFixed(1)} s → ${path.relative(REPO, file)}`);
}

async function main() {
    const a = parseArgs(process.argv.slice(2));
    const cacheFile = path.join(a.cache, `${a.area}.${a.bbox.join('_')}.overpass.json`);
    if (a.refresh || !fs.existsSync(cacheFile)) await download(a.bbox, cacheFile);
    else console.log(`Using cached OSM download ${path.relative(REPO, cacheFile)}`);

    const t0 = process.hrtime.bigint();
    const osm = JSON.parse(fs.readFileSync(cacheFile, 'utf8'));
    const tParsed = process.hrtime.bigint();
    const { graph, stats } = buildGraph(osm, { area: a.area, bbox: a.bbox, keepSidewalks: a.keepSidewalks, dropMinorService: a.dropMinorService });
    const tBuilt = process.hrtime.bigint();
    const { bin, manifest } = F.encodeGraph(graph);
    const tEncoded = process.hrtime.bigint();
    const ms = (x, y) => Number(y - x) / 1e6;

    fs.mkdirSync(a.out, { recursive: true });
    fs.writeFileSync(path.join(a.out, 'graph.bin'), bin);
    const gz = zlib.gzipSync(bin, { level: 9 });
    const br = zlib.brotliCompressSync(bin, { params: { [zlib.constants.BROTLI_PARAM_QUALITY]: 11 } });
    manifest.build = {
        keepSidewalks: a.keepSidewalks,
        dropMinorService: a.dropMinorService,
        stats,
        timingsMs: { parseOsmJson: ms(t0, tParsed), buildGraph: ms(tParsed, tBuilt), encode: ms(tBuilt, tEncoded) },
        sizes: { raw: bin.length, gzip9: gz.length, brotli11: br.length },
    };
    fs.writeFileSync(path.join(a.out, 'manifest.json'), JSON.stringify(manifest, null, 1));

    const mb = (b) => (b / 1048576).toFixed(2) + ' MiB';
    console.log(`Area ${a.area} ${a.bbox.join(',')} (OSM ${graph.osmTimestamp || '?'})`);
    console.log(`  highway ways ${stats.highwayWays} → kept ${stats.keptWays} (ride ${stats.keptByMode.ride}, walk ${stats.keptByMode.walk}; sidewalk/crossing ways dropped ${stats.droppedSidewalkWays})`);
    console.log(`  nodes ${stats.nodes}  edges ${stats.edges} (ride ${stats.rideEdges}, walk ${stats.walkEdges})  ride ${stats.rideKm.toFixed(0)} km, walk ${stats.walkKm.toFixed(0)} km  geometry points ${manifest.geomPoints}`);
    console.log(`  graph.bin ${mb(bin.length)} raw, ${mb(gz.length)} gzip -9, ${mb(br.length)} brotli 11`);
    console.log(`  per section: ${manifest.sections.map(s => `${s.name} ${(s.count * TYPE_BYTES[s.type] / 1024).toFixed(0)}K`).join(', ')}`);
    console.log(`  time: parse OSM JSON ${manifest.build.timingsMs.parseOsmJson.toFixed(0)} ms, build ${manifest.build.timingsMs.buildGraph.toFixed(0)} ms, encode ${manifest.build.timingsMs.encode.toFixed(0)} ms; peak RSS ${(process.resourceUsage().maxRSS / 1024).toFixed(0)} MiB`);
    console.log(`  → ${path.relative(REPO, a.out)}`);
}

const TYPE_BYTES = { Int32Array: 4, Uint8Array: 1, Uint32Array: 4, Float32Array: 4, Uint16Array: 2, Int16Array: 2 };

main().catch((err) => { console.error(err.stack || err, err.cause || ''); process.exit(1); });
