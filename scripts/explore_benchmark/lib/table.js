// Plain-text tables for the Explore benchmark. Pure functions.
'use strict';

/** Columns: [header, key, decimals, better] — better is 'lower', 'higher' or null. */
const COLUMNS = [
    ['km', 'km', 1, null],
    ['tiles', 'newTiles', 0, 'higher'],
    ['t/km', 'tilesPerKm', 2, 'higher'],
    ['turns', 'turns', 0, 'lower'],
    ['turn/km', 'turnsPerKm', 2, 'lower'],
    ['U', 'uturns', 0, 'lower'],
    ['spurs', 'spurs', 0, 'lower'],
    ['wasted', 'wastedSpurs', 0, 'lower'],
    ['w.km', 'wastedKm', 1, 'lower'],
    ['left', 'clusterTilesLeft', 0, 'lower'],
    ['unreach', 'unreachable', 0, null],
    ['capped', 'sweepCapped', 0, null],
    ['walk m', 'walkM', 0, null],
    ['calls', 'calls', 0, null],
    ['s', 'seconds', 0, null],
];

function fmt(v, decimals) {
    if (v === null || v === undefined || Number.isNaN(v)) return '-';
    if (typeof v === 'boolean') return v ? 'y' : 'n';
    return typeof v === 'number' ? v.toFixed(decimals) : String(v);
}

function fmtDelta(d, decimals) {
    if (d === null || Number.isNaN(d)) return '-';
    const s = d.toFixed(decimals);
    if (Number(s) === 0) return '=';
    return d > 0 ? `+${s}` : s;
}

/** Render rows (arrays of strings) as an aligned table; first column left-aligned. */
function render(header, rows) {
    const widths = header.map((h, i) => Math.max(h.length, ...rows.map(r => (r[i] || '').length)));
    const line = (r) => r.map((c, i) => (i === 0 ? (c || '').padEnd(widths[i]) : (c || '').padStart(widths[i]))).join('  ');
    return [line(header), widths.map(w => '-'.repeat(w)).join('  '), ...rows.map(line)].join('\n');
}

/** Flags shown after a row: '!' marks a result that shouldn't be trusted. */
function flags(r) {
    const f = [];
    if (r.error) f.push(`! ${r.error}`);
    if (r.failures) f.push(`! ${r.failures} route call(s) failed`);
    if (r.callBudgetHit) f.push('call budget hit');
    if (r.waterFailed) f.push(`! water lookup failed for ${r.waterFailed} box(es)`);
    if (r.direction) f.push(`[${r.direction}]`);
    return f.join(' ');
}

function metricCells(r) {
    return COLUMNS.map(([, key, dec]) => (r && !r.error ? fmt(r[key], dec) : '-'));
}

/**
 * One run: results = { scenario: metrics }.
 */
function resultsTable(results) {
    const header = ['scenario', ...COLUMNS.map(c => c[0]), ''];
    const rows = Object.entries(results).map(([name, r]) => [name, ...metricCells(r), flags(r)]);
    return render(header, rows);
}

/**
 * Before/after: two { scenario: metrics } maps. For each scenario a row per
 * side and a delta row; scenarios missing on one side show '-'. The delta of
 * a better/worse metric gets a trailing '+' (better) or '-' (worse) marker.
 */
function compareTable(before, after, labels = ['before', 'after']) {
    const header = ['scenario', '', ...COLUMNS.map(c => c[0]), ''];
    const names = [...new Set([...Object.keys(before), ...Object.keys(after)])];
    const rows = [];
    for (const name of names) {
        const a = before[name], b = after[name];
        rows.push([name, labels[0], ...metricCells(a), a ? flags(a) : '(not run)']);
        rows.push(['', labels[1], ...metricCells(b), b ? flags(b) : '(not run)']);
        const ok = a && b && !a.error && !b.error;
        rows.push(['', 'Δ', ...COLUMNS.map(([, key, dec, better]) => {
            if (!ok || typeof a[key] !== 'number' || typeof b[key] !== 'number') return '-';
            // Delta of the shown (rounded) values, so 0.7 -> 0.7 reads "=".
            const d = Number(b[key].toFixed(dec)) - Number(a[key].toFixed(dec));
            const s = fmtDelta(d, dec);
            if (!better || s === '=') return s;
            const improved = better === 'higher' ? d > 0 : d < 0;
            return s + (improved ? ' ✓' : ' ✗');
        }), '']);
    }
    return render(header, rows);
}

module.exports = { COLUMNS, fmt, fmtDelta, render, resultsTable, compareTable };
