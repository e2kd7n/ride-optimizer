// Planner registry. Every planner takes the same scenarios and returns the
// same shape (see the contract at the top of ors.js), so the ORS pipeline
// and the own-router local planner (#643, M3+) are measured side by side.
'use strict';

const PLANNERS = {
    ors: () => require('./ors').createPlanner,
    // local: () => require('./local').createPlanner,   // own router, #648/#650
};

function getPlanner(name) {
    const load = PLANNERS[name];
    if (!load) {
        throw new Error(`Unknown planner "${name}" (have: ${Object.keys(PLANNERS).join(', ')}). ` +
            'The local planner arrives with the own router (#648, #650): add planners/local.js and register it here.');
    }
    return load();
}

module.exports = { getPlanner, PLANNER_NAMES: Object.keys(PLANNERS) };
