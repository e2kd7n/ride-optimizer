// Unit tests for the own router's bike-access model (tools/router/lib/access_model.js,
// plans/own-router/ARCHITECTURE.md §4.1 / R3). One case per row of the table.
// Run: node --test tests/js   (also run from pytest via tests/test_explore_js.py)
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const { classifyWay, nodeFlags } = require(path.join(__dirname, '..', '..', 'tools', 'router', 'lib', 'access_model.js'));
const F = require(path.join(__dirname, '..', '..', 'static', 'js', 'router', 'graph-format.js'));

const mode = (tags, opts) => { const c = classifyWay(tags, opts); return c ? c.mode : null; };

test('cycleways and bike-permitted paths are ride', () => {
    assert.equal(mode({ highway: 'cycleway' }), 'ride');
    assert.equal(mode({ highway: 'path', bicycle: 'designated' }), 'ride');
    assert.equal(mode({ highway: 'path', bicycle: 'yes' }), 'ride');
    assert.equal(mode({ highway: 'footway', bicycle: 'yes' }), 'ride');
});

test('ordinary streets are ride; primary/secondary are flagged busy', () => {
    for (const hw of ['residential', 'living_street', 'unclassified', 'tertiary', 'service', 'track']) {
        assert.equal(mode({ highway: hw }), 'ride', hw);
        assert.equal(classifyWay({ highway: hw }).busy, false, hw);
    }
    for (const hw of ['secondary', 'primary', 'primary_link']) {
        const c = classifyWay({ highway: hw });
        assert.equal(c.mode, 'ride', hw);
        assert.equal(c.busy, true, hw);
    }
});

test('trunk and motorway are excluded unless bicycle=yes', () => {
    assert.equal(mode({ highway: 'motorway' }), null);
    assert.equal(mode({ highway: 'trunk' }), null);
    assert.equal(mode({ highway: 'trunk', bicycle: 'yes' }), 'ride');
});

test('footways, pedestrian streets, plain paths and bridleways are walk', () => {
    for (const hw of ['footway', 'pedestrian', 'path', 'bridleway']) assert.equal(mode({ highway: hw }), 'walk', hw);
    assert.equal(mode({ highway: 'cycleway', bicycle: 'dismount' }), 'walk');
});

test('steps are walk, and can be left out of the graph', () => {
    assert.equal(mode({ highway: 'steps' }), 'walk');
    assert.equal(classifyWay({ highway: 'steps' }).cls, 'steps');
    assert.equal(mode({ highway: 'steps' }, { keepSteps: false }), null);
});

test('access=no/private and bicycle=no exclude riding', () => {
    assert.equal(mode({ highway: 'residential', access: 'private' }), null);
    assert.equal(mode({ highway: 'service', access: 'no' }), null);
    assert.equal(mode({ highway: 'residential', access: 'private', bicycle: 'yes' }), 'ride');
    assert.equal(mode({ highway: 'residential', bicycle: 'no' }), null);
    // No riding, but pedestrians may use it → walk the bike.
    assert.equal(mode({ highway: 'path', bicycle: 'no' }), 'walk');
    assert.equal(mode({ highway: 'residential', bicycle: 'no', foot: 'yes' }), 'walk');
    assert.equal(mode({ highway: 'footway', access: 'private' }), null);
    assert.equal(mode({ highway: 'footway', foot: 'no' }), null);
});

test('oneway handling: yes, -1, roundabouts, oneway:bicycle=no, contraflow lanes', () => {
    assert.equal(classifyWay({ highway: 'residential', oneway: 'yes' }).oneway, 1);
    assert.equal(classifyWay({ highway: 'residential', oneway: '-1' }).oneway, -1);
    assert.equal(classifyWay({ highway: 'residential', junction: 'roundabout' }).oneway, 1);
    assert.equal(classifyWay({ highway: 'residential', oneway: 'yes', 'oneway:bicycle': 'no' }).oneway, 0);
    assert.equal(classifyWay({ highway: 'residential', oneway: 'yes', cycleway: 'opposite_lane' }).oneway, 0);
    assert.equal(classifyWay({ highway: 'residential' }).oneway, 0);
    // Walking a bike against a one-way footway is fine: walk edges are two-way.
    assert.equal(classifyWay({ highway: 'footway', oneway: 'yes' }).oneway, 0);
});

test('sidewalks and crossings are dropped unless asked for', () => {
    assert.equal(mode({ highway: 'footway', footway: 'sidewalk' }), null);
    assert.equal(mode({ highway: 'footway', footway: 'crossing' }), null);
    const c = classifyWay({ highway: 'footway', footway: 'sidewalk' }, { keepSidewalks: true });
    assert.equal(c.mode, 'walk');
    assert.equal(c.sidewalk, true);
    // A sidewalk you may ride on is a bike path, kept regardless.
    assert.equal(mode({ highway: 'footway', footway: 'sidewalk', bicycle: 'designated' }), 'ride');
});

test('non-ways and areas are excluded', () => {
    for (const hw of ['construction', 'proposed', 'platform', 'raceway', 'corridor', 'elevator']) {
        assert.equal(mode({ highway: hw }), null, hw);
    }
    assert.equal(mode({ highway: 'service', area: 'yes' }), null);
    assert.equal(mode({}), null);
});

test('surface: explicit tag wins, then a per-class default', () => {
    assert.equal(classifyWay({ highway: 'residential' }).surface, 'paved');
    assert.equal(classifyWay({ highway: 'residential', surface: 'gravel' }).surface, 'unpaved');
    assert.equal(classifyWay({ highway: 'track' }).surface, 'unpaved');
    assert.equal(classifyWay({ highway: 'path', surface: 'asphalt' }).surface, 'paved');
    assert.equal(classifyWay({ highway: 'footway' }).surface, 'unknown');
});

test('minor service roads are flagged', () => {
    assert.equal(classifyWay({ highway: 'service', service: 'parking_aisle' }).minorService, true);
    assert.equal(classifyWay({ highway: 'service', service: 'alley' }).minorService, false);
});

test('node flags: signals, stops, barriers (not kerbs), crossings', () => {
    assert.equal(nodeFlags({ highway: 'traffic_signals' }, F), F.NODE_SIGNALS);
    assert.equal(nodeFlags({ highway: 'stop' }, F), F.NODE_STOP);
    assert.equal(nodeFlags({ barrier: 'bollard' }, F), F.NODE_BARRIER);
    assert.equal(nodeFlags({ barrier: 'kerb' }, F), 0);
    assert.equal(nodeFlags({ highway: 'crossing', crossing: 'traffic_signals' }, F), F.NODE_SIGNALS | F.NODE_CROSSING);
    assert.equal(nodeFlags(undefined, F), 0);
});
