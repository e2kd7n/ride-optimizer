/**
 * The bike-access model (plans/own-router/ARCHITECTURE.md §4.1, R3): one
 * table that turns an OSM way's tags into how the router may use it.
 * Unit-tested per tag combination in tests/js/router-access-model.test.js.
 *
 * classifyWay(tags, opts) → null (unusable) or
 *   { mode: 'ride'|'walk', cls, busy, surface: 'paved'|'unpaved'|'unknown',
 *     oneway: 0 | 1 | -1, sidewalk, minorService }
 *
 * oneway is only ever set on ride edges: walking a bike against a one-way
 * footway or road is legal, so walk edges are two-way.
 */
'use strict';

const YES = new Set(['yes', 'designated', 'permissive', 'official']);
const NO = new Set(['no', 'private', 'use_sidepath']);
const RIDE_ROADS = new Set([
    'residential', 'living_street', 'unclassified', 'tertiary', 'tertiary_link',
    'service', 'road', 'track', 'busway',
]);
const BUSY_ROADS = new Set(['secondary', 'secondary_link', 'primary', 'primary_link']);
const FAST_ROADS = new Set(['trunk', 'trunk_link', 'motorway', 'motorway_link']);
const WALK_WAYS = new Set(['footway', 'pedestrian', 'bridleway', 'steps', 'corridor']);
const NEVER = new Set([
    'construction', 'proposed', 'planned', 'abandoned', 'disused', 'razed', 'platform',
    'raceway', 'bus_guideway', 'escape', 'elevator', 'rest_area', 'services', 'emergency_bay',
    'via_ferrata', 'bus_stop',
]);
const PAVED = new Set([
    'paved', 'asphalt', 'concrete', 'concrete:plates', 'concrete:lanes', 'paving_stones',
    'sett', 'chipseal', 'metal', 'bricks', 'brick', 'cobblestone', 'unhewn_cobblestone',
]);
const UNPAVED = new Set([
    'unpaved', 'gravel', 'fine_gravel', 'compacted', 'dirt', 'earth', 'ground', 'grass',
    'sand', 'mud', 'pebblestone', 'woodchips', 'grass_paver', 'rock',
]);
const MINOR_SERVICE = new Set(['parking_aisle', 'driveway', 'drive-through']);

function classOf(hw) {
    if (hw === 'living_street') return 'residential';
    if (hw === 'tertiary_link') return 'tertiary';
    if (hw === 'secondary_link') return 'secondary';
    if (hw === 'primary_link') return 'primary';
    if (FAST_ROADS.has(hw)) return 'trunk';
    if (hw === 'corridor') return 'footway';
    if (hw === 'busway') return 'service';
    const known = ['cycleway', 'path', 'residential', 'unclassified', 'tertiary', 'secondary',
        'primary', 'service', 'track', 'footway', 'pedestrian', 'steps', 'bridleway', 'road'];
    return known.includes(hw) ? hw : 'other';
}

function surfaceOf(tags, hw) {
    const s = tags.surface;
    if (s && PAVED.has(s)) return 'paved';
    if (s && UNPAVED.has(s)) return 'unpaved';
    if (s) return 'unknown';
    if (hw === 'track') return 'unpaved';
    if (RIDE_ROADS.has(hw) || BUSY_ROADS.has(hw) || hw === 'cycleway' || FAST_ROADS.has(hw)) return 'paved';
    return 'unknown';
}

function onewayOf(tags, hw) {
    const ob = tags['oneway:bicycle'];
    if (ob === 'no') return 0;
    if (ob === 'yes' || ob === '1') return 1;
    if (ob === '-1') return -1;
    // Contraflow lanes make a one-way street two-way for bikes.
    for (const k of ['cycleway', 'cycleway:left', 'cycleway:right', 'cycleway:both']) {
        const v = tags[k];
        if (v === 'opposite' || v === 'opposite_lane' || v === 'opposite_track') return 0;
    }
    const o = tags.oneway;
    if (o === 'yes' || o === '1' || o === 'true') return 1;
    if (o === '-1' || o === 'reverse') return -1;
    if (o === 'no') return 0;
    if (tags.junction === 'roundabout' || tags.junction === 'circular') return 1;
    if (hw === 'motorway' || hw === 'motorway_link') return 1;
    return 0;
}

/**
 * opts.keepSidewalks — keep footway=sidewalk|crossing ways (default false:
 *   they run beside a rideable road and inflate the graph without unlocking
 *   anything; the M0 spike measures both).
 * opts.dropMinorService — leave out service=parking_aisle|driveway|drive-through
 *   (default false; the M0 spike measures what they cost).
 * opts.keepSteps — keep highway=steps as (heavily priced) walk edges (default true;
 *   the planner keeps them off by default, the graph still carries them).
 */
function classifyWay(tags, opts = {}) {
    const hw = tags && tags.highway;
    if (!hw || NEVER.has(hw)) return null;
    if (tags.area === 'yes' && hw !== 'pedestrian') return null; // plazas are areas, not ways
    if (tags.indoor === 'yes' || hw === 'corridor') return null;

    const bicycle = tags.bicycle, foot = tags.foot, access = tags.access;
    const sidewalk = hw === 'footway' && (tags.footway === 'sidewalk' || tags.footway === 'crossing');
    if (sidewalk && !opts.keepSidewalks && !YES.has(bicycle)) return null;
    if (hw === 'steps' && opts.keepSteps === false) return null;

    const bikeYes = YES.has(bicycle);
    const bikeNo = NO.has(bicycle);
    const accessNo = NO.has(access) || access === 'customers' || access === 'delivery';
    const footYes = YES.has(foot);
    const footNo = NO.has(foot);

    let mode;
    if (bicycle === 'dismount') mode = 'walk';
    else if (FAST_ROADS.has(hw)) mode = bikeYes ? 'ride' : null;
    else if (hw === 'cycleway') mode = 'ride';
    else if (hw === 'steps') mode = 'walk';
    else if (hw === 'path') mode = bikeYes ? 'ride' : 'walk';
    else if (WALK_WAYS.has(hw)) mode = bikeYes ? 'ride' : 'walk';
    else if (RIDE_ROADS.has(hw) || BUSY_ROADS.has(hw)) mode = 'ride';
    else mode = 'ride'; // other/unknown highway values that survived NEVER: treat as a road

    if (mode === 'ride' && bikeNo) {
        // No riding; walking the bike stays legal where pedestrians may go.
        const pedestrianWay = WALK_WAYS.has(hw) || hw === 'path' || hw === 'cycleway';
        mode = (footYes || (pedestrianWay && !footNo)) ? 'walk' : null;
    }
    if (mode && accessNo && !bikeYes) mode = footYes ? 'walk' : null;
    if (mode === 'walk' && footNo && !bikeYes) mode = null;
    if (!mode) return null;

    const service = tags.service;
    if (opts.dropMinorService && hw === 'service' && MINOR_SERVICE.has(service)) return null;
    return {
        mode,
        cls: classOf(hw),
        busy: BUSY_ROADS.has(hw) || FAST_ROADS.has(hw),
        surface: surfaceOf(tags, hw),
        oneway: mode === 'ride' ? onewayOf(tags, hw) : 0,
        sidewalk,
        minorService: hw === 'service' && MINOR_SERVICE.has(service),
    };
}

/** Turn-relevant node tags → graph-format NODE_* bits. */
function nodeFlags(tags, F) {
    if (!tags) return 0;
    let f = 0;
    const hw = tags.highway;
    if (hw === 'traffic_signals' || tags.crossing === 'traffic_signals') f |= F.NODE_SIGNALS;
    if (hw === 'stop' || hw === 'give_way') f |= F.NODE_STOP;
    if (tags.barrier && tags.barrier !== 'kerb' && tags.barrier !== 'no') f |= F.NODE_BARRIER;
    if (hw === 'crossing' || tags.crossing) f |= F.NODE_CROSSING;
    return f;
}

module.exports = { classifyWay, nodeFlags };
