// Fixed benchmark scenarios (north-side Chicago and the north suburbs).
//
// Privacy: start points are deliberately coarse (two decimals, ~1 km) and are
// NOT the rider's home; nothing here is read from the app's home location.
// Keep it that way when adding scenarios (CLAUDE.md "Privacy").
//
// Shape: { name: {
//   desc,
//   start: {lat, lon}, end: {lat, lon} | null (null = round trip),
//   area: [S, W, N, E] | null   rider-drawn target area (also the fence when start/end are inside),
//   view: [S, W, N, E]          map viewport when there is no drawn area (coverage horizon),
//   km,                         distance target (the UI's minutes x speed, converted),
//   optimizeFor: 'infill' | 'frontier' | 'tiles' | 'efficiency'   (default 'infill' = Fill gaps),
//   shape?: 'loop' | 'out_and_back', direction?: Phase-1 direction to plot (default: the one
//   with the most unvisited tiles), refineOpts?: extra refineRoute options } }
//
// Zoom is 17 (squadratinhos) throughout. Replace the whole set with
// `--scenarios-file <file.json>` (same shape) to benchmark another area.
'use strict';

const MI = 1.609344;

module.exports = {
    // The 2026-11-08 reference: Edgewater start, drawn box over Skokie /
    // Lincolnwood / West Ridge, 150 min at 16 mph, Loop, Fill gaps.
    'drawn-box': {
        desc: 'Edgewater loop into a drawn box to the NW (the 2026-11-08 reference)',
        start: { lat: 41.99, lon: -87.66 }, end: null,
        area: [41.983, -87.765, 42.062, -87.655], km: 40 * MI, optimizeFor: 'infill',
    },
    // Dense, heavily-ridden ground around the start, no drawn area: coverage
    // is the map viewport.
    'home-loop': {
        desc: 'Edgewater loop, no drawn area (dense, mostly-claimed ground)',
        start: { lat: 41.99, lon: -87.66 }, end: null,
        area: null, view: [41.92, -87.93, 42.08, -87.62], km: 24.9 * MI, optimizeFor: 'infill',
    },
    // Frontier mode: push out to the edge of explored ground.
    frontier: {
        desc: 'Edgewater loop, Frontier mode, wide viewport',
        start: { lat: 41.99, lon: -87.66 }, end: null,
        area: null, view: [41.92, -87.95, 42.14, -87.62], km: 30 * MI, optimizeFor: 'frontier',
    },
    // Wild point-to-point through the same drawn-box ground.
    ptp: {
        desc: 'Point-to-point (wild) across West Ridge / Lincolnwood',
        start: { lat: 42.00, lon: -87.69 }, end: { lat: 41.99, lon: -87.69 },
        area: [41.975, -87.775, 42.050, -87.665], km: 35 * MI, optimizeFor: 'infill',
    },
    // The rider's own example (confirmed 2026-12-11): just north of Lake-Cook
    // Road at Hastings Ave, the Stonegate Dr / Timber Hill streets reach Marion
    // Ave only through a short footway (OSM way 276426445, highway=footway, no
    // bicycle tag), so ORS goes around via Green Bay Rd. Private path/steps
    // next to it (ways 1187674063, 1187674059) must NOT be used. A planner with
    // walk connections (own router) should take the footway.
    'lake-cook': {
        desc: 'Lake-Cook Rd at Hastings Ave: streets joined only by a footway (rider example)',
        start: { lat: 42.16, lon: -87.79 }, end: null,
        area: [42.145, -87.81, 42.17, -87.77], km: 10 * MI, optimizeFor: 'infill',
    },
};
