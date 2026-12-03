'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

async function run() {
    const { script, scheduled } = JSON.parse(fs.readFileSync(0, 'utf8'));
    const elements = new Map();
    const listeners = [];
    const intervals = new Map();
    const requests = [];
    let id = 0;
    let respond = async () => ({ ok: true, status: 200, json: async () => scheduled });
    const element = key => {
        if (!elements.has(key)) elements.set(key, {
            innerHTML: '', textContent: '', disabled: false, style: {},
        });
        return elements.get(key);
    };
    const context = vm.createContext({
        console, AbortSignal,
        document: {
            getElementById: element,
            addEventListener: (event, callback) => listeners.push(callback),
        },
        window: { prompt() { assert.fail('Idle refresh must not prompt for tokens'); } },
        sessionStorage: {
            getItem: () => null, removeItem() {},
            setItem() { assert.fail('Idle refresh must not save crawl credentials'); },
        },
        setInterval: (callback, delay) => {
            intervals.set(++id, { callback, delay });
            return id;
        },
        clearInterval: timer => intervals.delete(timer),
        setTimeout: () => ++id, clearTimeout() {},
        fetch: (url, options) => {
            requests.push({ url, options });
            return respond();
        },
    });
    vm.runInContext(script, context); // Parse and execute the Python-rendered JS.
    const startup = listeners.find(fn => fn.toString().includes('_idleStatusTimer'));
    assert.ok(startup);
    startup();
    assert.equal(intervals.size, 1);
    const idle = [...intervals.values()][0];
    assert.equal(idle.delay, 60000);
    assert.equal(requests.length, 0);
    const previousHistory = element('historyTbody').innerHTML = 'previous history';
    element('reindexMsg').textContent = 'previous message';
    element('expiringBtn').disabled = true;
    await idle.callback();
    assert.match(element('emailAlertStatus').innerHTML, /throttled until/);
    assert.notEqual(element('emailLastSent').textContent, '—');
    assert.equal(element('reindexBtn').disabled, false);
    assert.equal(element('expiringBtn').disabled, true);
    assert.equal(element('historyTbody').innerHTML, previousHistory);
    assert.equal(element('reindexMsg').textContent, 'previous message');
    assert.equal(context._pollTimer, null);
    assert.equal(intervals.size, 1);
    assert.equal(requests[0].url, '/admin/crawl/status');
    assert.equal(requests[0].options.credentials, 'same-origin');
    assert.equal(requests[0].options.cache, 'no-store');
    assert.equal(requests[0].options.headers, undefined);
    assert.ok(requests[0].options.signal instanceof AbortSignal);

    // A scheduled success clears the throttle on the next quiet refresh.
    respond = async () => ({ ok: true, status: 200, json: async () => ({
        ...scheduled, email_alerts: { ...scheduled.email_alerts, throttled: false },
    }) });
    await idle.callback();
    assert.doesNotMatch(element('emailAlertStatus').innerHTML, /throttled until/);

    // Active polling owns updates, and slow idle requests cannot overlap.
    context._pollTimer = 99;
    const count = requests.length;
    await idle.callback();
    assert.equal(requests.length, count);
    context._pollTimer = null;
    let finish;
    respond = () => new Promise(resolve => { finish = resolve; });
    const pending = idle.callback();
    await idle.callback();
    assert.equal(requests.length, count + 1);
    context._pollTimer = 99;
    finish({ ok: true, status: 200, json: async () => scheduled });
    await pending;
    assert.doesNotMatch(element('emailAlertStatus').innerHTML, /throttled until/);
    context._pollTimer = null;

    // Transient errors leave the last status and timer intact and release the guard.
    for (const response of [
        () => Promise.reject(new Error('offline')),
        async () => ({ ok: false, status: 503 }),
        async () => ({ ok: true, status: 200, json: async () => { throw Error('bad JSON'); } }),
    ]) {
        respond = response;
        await idle.callback();
        assert.equal(context._idleStatusPending, false);
        assert.equal(intervals.size, 1);
    }
    // Expired staff sessions quietly stop background checks, without a token prompt.
    for (const status of [401, 403]) {
        respond = async () => ({ ok: false, status });
        await idle.callback();
        assert.equal(intervals.size, 0);
        assert.equal(context._idleStatusTimer, null);
        startup();
    }
    context.clearAdminSession();
    assert.equal(intervals.size, 0);
    process.stdout.write('Idle scheduled-alert, authentication and polling checks passed.\n');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
