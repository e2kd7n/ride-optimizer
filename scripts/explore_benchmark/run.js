#!/usr/bin/env node
// Explore routing benchmark (#644): fixed scenarios on the rider's real
// coverage and real water, real ORS routes through the live app, and a
// comparison table. Run it before and after any Explore routing change
// (static/js/explore.js refineRoute, explore-refine.js, exploration-worker.js)
// and put both tables in the commit or PR. See README.md.
//
//   ssh -N -L 18083:127.0.0.1:18083 admin@pi4          # tunnel to the app (separate shell)
//   node scripts/explore_benchmark/run.js              # every scenario, this checkout's static/js
//   node scripts/explore_benchmark/run.js --before-ref origin/main     # before/after in one go
//   node scripts/explore_benchmark/run.js --compare data/cache/explore_benchmark/main.json
//   node scripts/explore_benchmark/run.js --diff before.json after.json   # offline, no app
//
// Each scenario costs ~10-16 ORS calls (refineRoute's per-plot budget is 16);
// the client paces itself to --routes-per-min (default 30, the Pi allows 40).
//
// Baseline: code 7445dcb on the Pi's coverage of 2026-12-11, real water
// (deterministic: two full runs matched exactly; see README.md "Baseline").
//   scenario    km    tiles  t/km  turns  U   spurs  wasted (km)  left  unreach  calls
//   drawn-box   78.0  101    1.30  206    12  26     6 (0.7)      15    3        16
//   home-loop   47.8   61    1.28  116     4  12     4 (0.4)      12    3        16
//   frontier    60.3  105    1.74  119     5  16     4 (0.5)      58    0        12
//   ptp         66.9   80    1.20  155     7  15     1 (0.1)      15    3        16 (call budget hit)
//   lake-cook   18.5   19    1.02   40     6   7     0 (0.0)       5    0        12   (re-aimed 2026-12-11, dc19540)
// The 2026-11-08 reference (code 931e4b2, Nov coverage, shoreline approximation):
//   drawn-box 87.3 km · 109 tiles · 228 turns · 16 U-turns · 10 left. 931e4b2 on
//   today's coverage gives 83.1 km · 105 · 222 · 15 · 11, so most of that gap is new rides.
'use strict';

const fs = require('fs'), path = require('path'), { execFileSync } = require('child_process');
const { createAppClient } = require('./lib/app');
const { measure } = require('./lib/metrics');
const { resultsTable, compareTable } = require('./lib/table');
const { getPlanner } = require('./planners');

const REPO = path.resolve(__dirname, '..', '..');
const ZOOM = 17;
const AREA_PAD_DEG = 0.03;   // coverage loaded around a drawn area (the UI loads the whole viewport)
const CODE_FILES = ['exploration-worker.js', 'explore.js', 'explore-refine.js'];

const USAGE = `usage: node scripts/explore_benchmark/run.js [options]
  --code DIR             code under test: a dir with ${CODE_FILES.join(', ')} (default: static/js)
  --label NAME           name for the saved result (default: git short sha of --code, or its folder name)
  --before DIR|--before-ref REF   also run a "before" code dir (or git ref, files taken via git show)
                         and print a before/after table; --code / --label are the "after" side
  --compare FILE         compare this run against a saved result JSON
  --diff A.json B.json   only compare two saved results (no app, no ORS calls)
  --scenario a,b         run only these scenarios (default: all)
  --scenarios-file F     replace the built-in scenarios (same shape as scenarios.js)
  --planner NAME         planner to run (default: ors)
  --refine-opts JSON     extra refineRoute options, e.g. '{"callBudget":1000}'
  --base URL             app API base (default: $E2E_BASE or http://127.0.0.1:18083/api)
  --routes-per-min N     client-side cap on route calls (default 30)
  --out DIR              where results go (default: data/cache/explore_benchmark, gitignored)
  --list                 list the scenarios and exit`;

function parseArgs(argv) {
    const o = { planner: 'ors', routesPerMin: 30 };
    for (let i = 0; i < argv.length; i++) {
        const a = argv[i], next = () => { if (i + 1 >= argv.length) throw new Error(`${a} needs a value`); return argv[++i]; };
        switch (a) {
            case '--code': o.code = next(); break;
            case '--label': o.label = next(); break;
            case '--before': o.before = next(); break;
            case '--before-ref': o.beforeRef = next(); break;
            case '--compare': o.compare = next(); break;
            case '--diff': o.diff = [next(), next()]; break;
            case '--scenario': o.scenarios = next().split(',').map(s => s.trim()).filter(Boolean); break;
            case '--scenarios-file': o.scenariosFile = next(); break;
            case '--planner': o.planner = next(); break;
            case '--refine-opts': o.refineOpts = JSON.parse(next()); break;
            case '--base': o.base = next(); break;
            case '--routes-per-min': o.routesPerMin = Number(next()); break;
            case '--out': o.out = next(); break;
            case '--list': o.list = true; break;
            case '-h': case '--help': o.help = true; break;
            default: throw new Error(`unknown option ${a}`);
        }
    }
    return o;
}

function gitShort(dir) {
    try {
        const sha = execFileSync('git', ['-C', dir, 'rev-parse', '--short', 'HEAD'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
        const dirty = execFileSync('git', ['-C', dir, 'status', '--porcelain', '--', ...CODE_FILES],
            { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
        return sha + (dirty ? '-dirty' : '');
    } catch { return null; }
}

/** Write the code files of git `ref` to <out>/code-<ref>/ and return that dir. */
function codeFromRef(ref, outDir) {
    const dir = path.join(outDir, `code-${ref.replace(/[^\w.-]+/g, '_')}`);
    fs.mkdirSync(dir, { recursive: true });
    for (const f of CODE_FILES) {
        const src = execFileSync('git', ['-C', REPO, 'show', `${ref}:static/js/${f}`], { encoding: 'utf8', maxBuffer: 64 << 20 });
        fs.writeFileSync(path.join(dir, f), src);
    }
    return dir;
}

function loadJson(file) { return JSON.parse(fs.readFileSync(file, 'utf8')); }

/** Coverage + real roadless (water) for one scenario, loaded once per run. */
async function loadScenarioData(app, sc) {
    const horizon = sc.area || sc.view;
    if (!horizon) throw new Error('scenario needs an area or a view');
    const pad = sc.area ? AREA_PAD_DEG : 0;
    const box = [horizon[0] - pad, horizon[1] - pad, horizon[2] + pad, horizon[3] + pad];
    const cov = await app.coverage(box, ZOOM);
    const water = await app.roadless(box, ZOOM);
    cov.roadless_runs = water.runs;
    cov.zoom = ZOOM;
    if (!cov.bounds) cov.bounds = box;
    return { coverage: cov, horizon, waterFailed: water.failedBoxes, waterError: water.error };
}

async function runSide(planner, scenarioNames, scenarios, data, tileMath, opts) {
    const results = {}, routes = {};
    for (const name of scenarioNames) {
        const sc = scenarios[name], d = data[name];
        process.stderr.write(`${planner.label}: ${name}… `);
        try {
            const plan = await planner.plan(sc, { coverage: structuredClone(d.coverage), refineOpts: opts.refineOpts });
            const grid = tileMath.makeGrid(d.coverage);
            results[name] = { ...measure(plan, grid, d.horizon, tileMath), direction: plan.direction || null, waterFailed: d.waterFailed || 0 };
            routes[name] = { coords: plan.coords, stats: plan.stats || null, direction: plan.direction || null };
            process.stderr.write(`${results[name].km.toFixed(1)} km, ${results[name].newTiles} tiles, ${plan.calls} calls\n`);
        } catch (e) {
            results[name] = { error: e.message };
            process.stderr.write(`FAILED: ${e.message}\n`);
        }
    }
    return { results, routes };
}

function save(outDir, label, meta, side) {
    fs.mkdirSync(outDir, { recursive: true });
    const file = path.join(outDir, `${label}.json`);
    fs.writeFileSync(file, JSON.stringify({ ...meta, label, results: side.results }, null, 1));
    fs.writeFileSync(path.join(outDir, `${label}.routes.json`), JSON.stringify(side.routes));
    return file;
}

async function main() {
    const o = parseArgs(process.argv.slice(2));
    if (o.help) { console.log(USAGE); return; }

    if (o.diff) {
        const [a, b] = o.diff.map(loadJson);
        console.log(compareTable(a.results, b.results, [a.label || 'A', b.label || 'B']));
        return;
    }

    const scenarios = o.scenariosFile ? loadJson(o.scenariosFile) : require('./scenarios');
    if (o.list) {
        for (const [name, sc] of Object.entries(scenarios)) console.log(`${name.padEnd(12)} ${sc.desc || ''}`);
        return;
    }
    const names = o.scenarios || Object.keys(scenarios);
    for (const n of names) if (!scenarios[n]) throw new Error(`unknown scenario "${n}" (have: ${Object.keys(scenarios).join(', ')})`);

    const outDir = path.resolve(o.out || path.join(REPO, 'data', 'cache', 'explore_benchmark'));
    const base = o.base || process.env.E2E_BASE || 'http://127.0.0.1:18083/api';
    const app = createAppClient({ base, routesPerMin: o.routesPerMin });
    const createPlanner = getPlanner(o.planner);
    // The yardstick: this checkout's tile math, whatever code is under test.
    const tileMath = require(path.join(REPO, 'static', 'js', 'explore-refine.js'));

    const afterDir = path.resolve(o.code || path.join(REPO, 'static', 'js'));
    const sides = [];
    const beforeDir = o.beforeRef ? codeFromRef(o.beforeRef, outDir) : (o.before && path.resolve(o.before));
    if (beforeDir) {
        const p = createPlanner({ codeDir: beforeDir, app });
        p.label = o.beforeRef ? `before-${o.beforeRef.replace(/[^\w.-]+/g, '_')}` : `before-${gitShort(beforeDir) || path.basename(beforeDir)}`;
        sides.push(p);
    }
    const after = createPlanner({ codeDir: afterDir, app });
    after.label = o.label || gitShort(afterDir) || path.basename(afterDir);
    sides.push(after);

    // Data once per scenario, shared by both sides.
    const data = {};
    for (const n of names) {
        process.stderr.write(`loading coverage + water: ${n}… `);
        data[n] = await loadScenarioData(app, scenarios[n]);
        process.stderr.write(`${Object.keys(data[n].coverage.visited || {}).length} visited tiles, ` +
            `${data[n].coverage.roadless_runs.length} water runs${data[n].waterFailed ? ` (WATER FAILED: ${data[n].waterError || data[n].waterFailed + ' box(es)'})` : ''}\n`);
    }

    const meta = { planner: o.planner, date: new Date().toISOString(), base, refineOpts: o.refineOpts || null, scenarios: names };
    const outputs = [];
    for (const p of sides) {
        const side = await runSide(p, names, scenarios, data, tileMath, o);
        const file = save(outDir, p.label, { ...meta, codeDir: p.codeDir }, side);
        outputs.push({ label: p.label, results: side.results, file });
    }

    console.log('');
    if (outputs.length === 2) {
        console.log(compareTable(outputs[0].results, outputs[1].results, [outputs[0].label, outputs[1].label]));
    } else if (o.compare) {
        const prev = loadJson(o.compare);
        const prevRun = Object.fromEntries(Object.entries(prev.results).filter(([n]) => names.includes(n)));
        console.log(compareTable(prevRun, outputs[0].results, [prev.label || 'before', outputs[0].label]));
    } else {
        console.log(resultsTable(outputs[0].results));
    }
    console.log(`\nroute calls: ${app.counters.routeCalls}${app.counters.routeFailures ? ` (${app.counters.routeFailures} FAILED)` : ''}` +
        ` · saved: ${outputs.map(x => path.relative(process.cwd(), x.file)).join(', ')}`);
    console.log('left = cluster tiles left next to the route (independent check; includes tiles the sweep found unreachable, see "unreach")');
}

if (require.main === module) {
    main().catch(e => { console.error(e.message || e); process.exit(1); });
}

module.exports = { parseArgs };
