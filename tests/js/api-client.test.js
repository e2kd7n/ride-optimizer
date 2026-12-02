// #671: api-client retry policy for mutations, and one shared CSRF fetch.
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const MODULE = path.join(__dirname, '..', '..', 'static', 'js', 'api-client.js');

// api-client logs every attempt to the console; on stdout that interleaves
// with node --test's child-process protocol ("Unable to deserialize cloned
// data"). Keep it quiet.
for (const level of ['log', 'warn', 'error']) console[level] = () => {};

/** Fresh APIClient class with a scripted global fetch. `script` maps
 *  "METHOD path" to a list of responses used in order (last one repeats);
 *  a response is {status, body, headers} or the string 'network-error'. */
function load(script) {
    const calls = [];
    global.window = {};
    global.fetch = async (url, opts = {}) => {
        const key = `${(opts.method || 'GET').toUpperCase()} ${url}`;
        calls.push(key);
        const list = script[key] || [{ status: 200, body: {} }];
        const r = list.length > 1 ? list.shift() : list[0];
        if (r === 'network-error') throw new TypeError('fetch failed');
        return {
            ok: r.status >= 200 && r.status < 300,
            status: r.status,
            statusText: '',
            headers: { get: (h) => (r.headers || {})[h] || null },
            json: async () => r.body || {},
        };
    };
    delete require.cache[require.resolve(MODULE)];
    const APIClient = require(MODULE);
    return { APIClient, calls };
}

function client(APIClient) {
    const c = new APIClient('/api');
    c.retryDelay = 1;   // keep the backoff out of test time
    return c;
}

const CSRF = { status: 200, body: { csrf_token: 'tok' } };

test('one CSRF fetch shared by every client instance', async () => {
    const { APIClient, calls } = load({ 'GET /api/csrf-token': [CSRF] });
    const a = client(APIClient), b = client(APIClient), c = client(APIClient);
    await Promise.all([a._csrfReady, b._csrfReady, c._csrfReady]);
    assert.equal(calls.filter(k => k === 'GET /api/csrf-token').length, 1);
    assert.equal(b._csrfToken, 'tok');
});

test('a POST that hits a gateway timeout is not repeated', async () => {
    const { APIClient, calls } = load({ 'GET /api/csrf-token': [CSRF], 'POST /api/analyze': [{ status: 504 }] });
    await assert.rejects(client(APIClient).fetch('/analyze', { method: 'POST' }));
    assert.equal(calls.filter(k => k === 'POST /api/analyze').length, 1);
});

test('a POST that fails with a network error is not repeated', async () => {
    const { APIClient, calls } = load({ 'GET /api/csrf-token': [CSRF], 'POST /api/plans': ['network-error'] });
    await assert.rejects(client(APIClient).fetch('/plans', { method: 'POST' }));
    assert.equal(calls.filter(k => k === 'POST /api/plans').length, 1);
});

test('a rate-limited POST is retried (the server did not process it)', async () => {
    const { APIClient, calls } = load({
        'GET /api/csrf-token': [CSRF],
        'POST /api/exploration/route': [{ status: 429, headers: { 'Retry-After': '0' } }, { status: 200, body: { ok: 1 } }],
    });
    assert.deepEqual(await client(APIClient).fetch('/exploration/route', { method: 'POST' }), { ok: 1 });
    assert.equal(calls.filter(k => k === 'POST /api/exploration/route').length, 2);
});

test('a POST can opt back in to retries with maxAttempts', async () => {
    const { APIClient, calls } = load({
        'GET /api/csrf-token': [CSRF],
        'POST /api/x': [{ status: 503 }, { status: 200, body: { ok: 1 } }],
    });
    assert.deepEqual(await client(APIClient).fetch('/x', { method: 'POST', maxAttempts: 3 }), { ok: 1 });
    assert.equal(calls.filter(k => k === 'POST /api/x').length, 2);
});

test('GETs still retry transient errors', async () => {
    const { APIClient, calls } = load({ 'GET /api/status': [{ status: 503 }, { status: 200, body: { up: 1 } }] });
    assert.deepEqual(await client(APIClient).fetch('/status'), { up: 1 });
    assert.equal(calls.filter(k => k === 'GET /api/status').length, 2);
});

test('a rejected CSRF token is refreshed and retried once, even with maxAttempts: 1', async () => {
    const { APIClient, calls } = load({
        'GET /api/csrf-token': [CSRF],
        'POST /api/chat': [{ status: 400, body: { message: 'The CSRF token has expired.' } }, { status: 200, body: { reply: 'hi' } }],
    });
    const c = client(APIClient);
    assert.deepEqual(await c.fetch('/chat', { method: 'POST', maxAttempts: 1 }), { reply: 'hi' });
    assert.equal(calls.filter(k => k === 'POST /api/chat').length, 2);
    assert.equal(calls.filter(k => k === 'GET /api/csrf-token').length, 2);
});
