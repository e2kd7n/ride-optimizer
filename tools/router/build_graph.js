#!/usr/bin/env node
/**
 * Own router (#643): build one area's graph package (format v2: graph.bin +
 * manifest.json + the ways.bin debug sidecar) on this machine.
 *
 * Runs on a dev box, never on the Pi (ARCHITECTURE.md R4). To build the
 * rider's areas and upload them to the Pi, use tools/router/publish.js; this
 * script is for local builds and the Explore debug layer.
 *
 * usage:
 *   node tools/router/build_graph.js [--area chicago-north] [--bbox S,W,N,E]
 *        [--source geofabrik|overpass|<file.osm.pbf>] [--out <dir>]
 *        [--cache data/router/osm] [--keep-sidewalks] [--drop-minor-service] [--refresh]
 *
 * Input defaults to the smallest Geofabrik extract covering the area
 * (downloaded once to data/router/osm/, gitignored). The package goes to
 * static/router-debug/<area>/ (gitignored), which a local dev server's
 * /explore.html?router_debug=<area> draws.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const zlib = require('zlib');
const { buildArea } = require('./lib/area_build');

const REPO = path.join(__dirname, '..', '..');
const AREAS = {
    // Edgewater/Rogers Park up through the North Shore past Lake–Cook Road,
    // west to O'Hare's edge: covers every explore_benchmark scenario and
    // the Lake–Cook county-line cut-throughs, plus some lake for roadless.
    'chicago-north': [41.92, -87.93, 42.20, -87.62],
};

function parseArgs(argv) {
    const a = { area: 'chicago-north', source: 'geofabrik', keepSidewalks: false, dropMinorService: false, refresh: false };
    for (let i = 0; i < argv.length; i++) {
        const k = argv[i];
        if (k === '--area') a.area = argv[++i];
        else if (k === '--bbox') a.bbox = argv[++i].split(',').map(Number);
        else if (k === '--source') a.source = argv[++i];
        else if (k === '--out') a.out = argv[++i];
        else if (k === '--cache') a.cacheDir = argv[++i];
        else if (k === '--keep-sidewalks') a.keepSidewalks = true;
        else if (k === '--drop-minor-service') a.dropMinorService = true;
        else if (k === '--refresh') a.refresh = true;
        else throw new Error(`unknown argument ${k}`);
    }
    if (!/^[a-z0-9][a-z0-9-]{0,39}$/.test(a.area)) throw new Error('--area must be lowercase letters, digits and dashes');
    a.bbox = a.bbox || AREAS[a.area];
    if (!a.bbox || a.bbox.length !== 4 || a.bbox.some(Number.isNaN)) throw new Error('need --bbox S,W,N,E for a new area');
    a.out = path.resolve(a.out || path.join(REPO, 'static', 'router-debug', a.area + (a.keepSidewalks ? '-sidewalks' : '') + (a.dropMinorService ? '-nominor' : '')));
    return a;
}

async function main() {
    const a = parseArgs(process.argv.slice(2));
    const { bin, ways, manifest } = await buildArea(a);
    fs.mkdirSync(a.out, { recursive: true });
    fs.writeFileSync(path.join(a.out, 'graph.bin'), bin);
    fs.writeFileSync(path.join(a.out, 'ways.bin'), ways);
    manifest.build.sizes = { raw: bin.length, gzip9: zlib.gzipSync(bin, { level: 9 }).length, waysSidecar: ways.length };
    fs.writeFileSync(path.join(a.out, 'manifest.json'), JSON.stringify(manifest, null, 1));
    printSummary(manifest, path.relative(REPO, a.out));
}

function printSummary(m, where) {
    const st = m.build.stats, t = m.build.timingsMs;
    const mb = (b) => (b / 1048576).toFixed(2) + ' MiB';
    console.log(`Area ${m.area} ${m.bbox.join(',')} (OSM ${m.osmTimestamp || '?'}), format v${m.version}`);
    console.log(`  highway ways ${st.highwayWays} → kept ${st.keptWays} (ride ${st.keptByMode.ride}, walk ${st.keptByMode.walk}; sidewalk/crossing ways dropped ${st.droppedSidewalkWays})`);
    console.log(`  nodes ${st.nodes}  edges ${st.edges} (ride ${st.rideEdges}, walk ${st.walkEdges})  ride ${st.rideKm.toFixed(0)} km, walk ${st.walkKm.toFixed(0)} km  geometry points ${m.geomPoints}`);
    if (m.build.sizes) console.log(`  graph.bin ${mb(m.build.sizes.raw)} raw, ${mb(m.build.sizes.gzip9)} gzip -9; ways.bin ${mb(m.build.sizes.waysSidecar)}`);
    console.log(`  time: read ${(t.read / 1000).toFixed(1)} s, build ${(t.buildGraph / 1000).toFixed(1)} s, encode ${(t.encode / 1000).toFixed(1)} s; peak RSS ${m.build.peakRssMiB} MiB`);
    console.log(`  sha256 ${m.sha256}`);
    if (where) console.log(`  → ${where}`);
}

if (require.main === module) {
    main().catch((err) => { console.error(err.stack || err, err.cause || ''); process.exit(1); });
}

module.exports = { printSummary };
