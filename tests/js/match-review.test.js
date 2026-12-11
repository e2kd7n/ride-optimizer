// Pure helpers behind the match review page and nav badge (#617).
const test = require('node:test');
const assert = require('node:assert/strict');
const core = require('../../static/js/match-review-core.js');

test('badge is hidden for an empty queue and capped at 99+', () => {
    assert.equal(core.badgeText(0), '');
    assert.equal(core.badgeText(undefined), '');
    assert.equal(core.badgeText(-3), '');
    assert.equal(core.badgeText(7), '7');
    assert.equal(core.badgeText(99), '99');
    assert.equal(core.badgeText(300), '99+');
});

test('metrics read as the two numbers behind the decision', () => {
    assert.equal(core.describeMetrics(104.4, 0.926),
        '95% of each track within 104 m of the other, 93% overlap');
    assert.equal(core.describeMetrics(null, 0.9), '');
});

test('pair questions offer Same / Different / Not sure / Skip', () => {
    assert.deepEqual(core.answerButtons('pair').map(b => b.answer), ['same', 'different', 'unsure', null]);
    assert.deepEqual(core.answerButtons('groups').map(b => b.label), ['Same route', 'Different', 'Not sure', 'Skip']);
    assert.deepEqual(core.answerButtons('commute').map(b => b.answer), ['yes', 'no', null]);
    assert.deepEqual(core.answerButtons('conflict').map(b => b.answer), ['same', 'different', null]);
});

test('answer payloads carry what each question needs', () => {
    assert.deepEqual(core.answerPayload({ kind: 'pair', a: 1, b: 2 }, 'same'),
        { kind: 'pair', a: 1, b: 2, answer: 'same' });
    assert.deepEqual(core.answerPayload({ kind: 'commute', a: 5, direction: 'home_to_work' }, 'yes'),
        { kind: 'commute', a: 5, answer: 'yes', direction: 'home_to_work' });
    // A detour question has a reference ride (b) for the map, but the answer is about a alone.
    assert.deepEqual(core.answerPayload({ kind: 'detour', a: 5, b: 9 }, 'no'),
        { kind: 'detour', a: 5, answer: 'no' });
});

test('current decision and titles', () => {
    assert.equal(core.currentDecision({ kind: 'pair', current: 'same' }), 'Grouped as the same route');
    assert.equal(core.currentDecision({ kind: 'groups', current: 'different' }), 'Grouped as different routes');
    assert.equal(core.questionTitle({ kind: 'commute' }), 'Is this a commute?');
    assert.equal(core.questionTitle({ kind: 'unknown' }), 'Same route?');
});

test('group change reads as fewer / more groups', () => {
    assert.equal(core.groupChangeText(-6), 'about 6 fewer groups');
    assert.equal(core.groupChangeText(-1), 'about 1 fewer group');
    assert.equal(core.groupChangeText(2), 'about 2 more groups');
    assert.equal(core.groupChangeText(0), 'about the same number of groups');
});
