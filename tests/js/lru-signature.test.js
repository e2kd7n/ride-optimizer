// #661: bounded Explore caches and the "same tiles, skip the redraw" signature.
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const R = require(path.join(__dirname, '..', '..', 'static', 'js', 'explore-refine.js'));

test('LruMap evicts the least recently used entry past its cap', () => {
    const m = new R.LruMap(3);
    m.set('a', 1).set('b', 2).set('c', 3);
    assert.equal(m.get('a'), 1);          // a is now most recent
    m.set('d', 4);                        // evicts b
    assert.deepEqual([...m.keys()], ['c', 'a', 'd']);
    assert.equal(m.get('b'), undefined);
    m.set('c', 30);                       // re-set refreshes, no growth
    assert.equal(m.size, 3);
    assert.deepEqual([...m.keys()], ['a', 'd', 'c']);
});

test('LruMap stays bounded under many distinct keys', () => {
    const m = new R.LruMap(30);
    for (let i = 0; i < 1000; i++) m.set(`14:${i}`, { visited: {} });
    assert.equal(m.size, 30);
    assert.ok(m.has('14:999') && !m.has('14:969'));
});

test('coverageSignature: same tiles same signature, any change differs', () => {
    const base = { zoom: 17, visited: { '1,2': 1, '3,4': 1 }, yard: [], computed_at: 'a' };
    const again = { zoom: 17, visited: { '1,2': 1, '3,4': 1 }, yard: [], computed_at: 'b' };
    assert.equal(R.coverageSignature(base), R.coverageSignature(again));
    const variants = [
        { ...base, visited: { '1,2': 1, '3,5': 1 } },
        { ...base, visited: { '1,2': 1 } },
        { ...base, zoom: 14 },
        { ...base, yard: ['1,2'] },
        // concatenation must not collide: "1,23,4" vs "1,2" + "3,4"
        { ...base, visited: { '1,23': 1, ',4': 1 } },
    ];
    for (const v of variants) assert.notEqual(R.coverageSignature(v), R.coverageSignature(base));
    assert.equal(R.coverageSignature(null), 'none');
});
