'use strict';

// Exercise the handler rendered on the dashboard, with no live HTTP calls.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

async function run() {
  const { script, click } = JSON.parse(fs.readFileSync(0, 'utf8'));
  const attributes = new Map();
  const button = {
    getAttribute: key => attributes.get(key),
    setAttribute: (key, value) => attributes.set(key, value),
    removeAttribute: key => attributes.delete(key),
  };
  const badge = { textContent: 'No active pause', className: 'badge badge-ok' };
  const detail = { textContent: 'No local rate-limit pause is active.' };
  const message = { textContent: '' };
  const checkedAttributes = new Map([['datetime', '2026-12-03T17:30:00Z']]);
  const checkedAt = {
    textContent: '2026-12-03 17:30:00 UTC',
    setAttribute: (key, value) => checkedAttributes.set(key, value),
  };
  const elements = {
    providerPauseRefresh: button, providerPauseBadge: badge,
    providerPauseDetail: detail, providerPauseMessage: message,
    providerPauseCheckedAt: checkedAt,
  };
  const bootElements = { emailAlertStatus: {}, emailLastSent: {} };
  let booting = true;
  let requests = 0;
  let respond;
  const context = vm.createContext({
    AbortSignal,
    document: {
      getElementById(id) {
        if (booting) return elements[id] ?? bootElements[id] ?? null;
        assert.ok(elements[id], `Refresh touched an unrelated element: ${id}`);
        return elements[id];
      },
      addEventListener() {},
    },
    fetch(url, options) {
      assert.equal(url, '/admin/provider-pause');
      assert.equal(options.credentials, 'same-origin');
      assert.equal(options.cache, 'no-store');
      requests++;
      return respond();
    },
  });
  vm.runInContext(script, context);
  booting = false;
  const refresh = () => vm.runInContext(click, context);
  const reply = (status, body) => ({ status, ok: status === 200, json: async () => body });

  let finish;
  respond = () => new Promise(resolve => { finish = resolve; });
  const pending = refresh();
  assert.match(message.textContent, /Refreshing/);
  assert.equal(attributes.get('aria-disabled'), 'true');
  assert.equal(checkedAt.textContent, '2026-12-03 17:30:00 UTC');
  await refresh();
  assert.equal(requests, 1);
  finish(reply(200, {
    badge: 'badge-run', label: 'Provider calls paused', detail: 'About 5 seconds remaining.',
    checked_at: '2026-12-03T17:31:00Z',
  }));
  await pending;
  assert.equal(badge.className, 'badge badge-run');
  assert.equal(badge.textContent, 'Provider calls paused');
  assert.equal(detail.textContent, 'About 5 seconds remaining.');
  assert.equal(message.textContent, 'Refreshed.');
  assert.equal(checkedAt.textContent, '2026-12-03 17:31:00 UTC');
  assert.equal(checkedAttributes.get('datetime'), '2026-12-03T17:31:00Z');
  assert.equal(attributes.has('aria-disabled'), false);

  for (const [response, notice] of [
    [() => reply(401), /Sign in/],
    [() => reply(403), /Sign in/],
    [() => reply(503), /Could not refresh/],
    [() => reply(200, {}), /Could not refresh/],
    [() => Promise.reject(new Error('Disconnected')), /Could not refresh/],
    [() => Promise.reject(new DOMException('Timed out', 'TimeoutError')), /Could not refresh/],
    ...[undefined, 'invalid', '2026-12-03T99:31:00Z'].map(checked_at => [
      () => reply(200, {
        badge: 'badge-ok', label: 'No active pause', detail: 'New detail', checked_at,
      }), /Could not refresh/,
    ]),
    [() => ({ ok: true, status: 200, json: async () => { throw new Error('Invalid JSON'); } }),
      /Could not refresh/],
  ]) {
    respond = response;
    await refresh();
    assert.match(message.textContent, notice);
    assert.match(message.textContent, /previous status/);
    assert.equal(badge.textContent, 'Provider calls paused');
    assert.equal(detail.textContent, 'About 5 seconds remaining.');
    assert.equal(checkedAt.textContent, '2026-12-03 17:31:00 UTC');
    assert.equal(checkedAttributes.get('datetime'), '2026-12-03T17:31:00Z');
    assert.equal(attributes.has('aria-disabled'), false);
  }
  respond = () => reply(200, {
    badge: 'badge-ok', label: 'No active pause', detail: 'No local rate-limit pause is active.',
    checked_at: '2026-12-03T17:32:00Z',
  });
  await refresh();
  assert.equal(badge.textContent, 'No active pause');
  assert.equal(checkedAt.textContent, '2026-12-03 17:32:00 UTC');
  assert.equal(checkedAttributes.get('datetime'), '2026-12-03T17:32:00Z');
  assert.equal(requests, 12);
}

run().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
