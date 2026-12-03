'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

async function run() {
  const { script } = JSON.parse(fs.readFileSync(0, 'utf8'));
  const attributes = new Map();
  const elements = {
    chatTimeoutRefresh: {
      getAttribute: key => attributes.get(key),
      setAttribute: (key, value) => attributes.set(key, value),
      removeAttribute: key => attributes.delete(key),
    },
    chatTimeoutMessage: { textContent: '' },
    'timeout-provider': { textContent: '0' },
    'timeout-queue': { textContent: '0' },
    'timeout-knowledge_base': { textContent: '0' },
  };
  const bootElements = { emailAlertStatus: {}, emailLastSent: {} };
  let booting = true;
  let respond;
  let requests = 0;
  const context = vm.createContext({
    AbortSignal,
    document: {
      getElementById(id) {
        if (booting) return elements[id] ?? bootElements[id] ?? null;
        assert.ok(elements[id], `Refresh touched another panel: ${id}`);
        return elements[id];
      },
      addEventListener() {},
    },
    fetch(url, options) {
      assert.equal(url, '/admin/chat-timeouts');
      assert.equal(options.credentials, 'same-origin');
      assert.equal(options.cache, 'no-store');
      requests++;
      return respond();
    },
  });
  vm.runInContext(script, context);
  booting = false;
  const refresh = () => vm.runInContext('refreshChatTimeouts()', context);
  const reply = (status, body) => ({ status, ok: status === 200, json: async () => body });
  let finish;
  respond = () => new Promise(resolve => { finish = resolve; });
  const pending = refresh();
  await refresh();
  assert.equal(requests, 1);
  assert.equal(attributes.get('aria-disabled'), 'true');
  finish(reply(200, { counts: { provider: 2, queue: 3, knowledge_base: 1 } }));
  await pending;
  assert.equal(elements['timeout-provider'].textContent, 2);
  assert.equal(elements['timeout-queue'].textContent, 3);
  assert.equal(elements['timeout-knowledge_base'].textContent, 1);
  assert.equal(elements.chatTimeoutMessage.textContent, 'Refreshed.');
  for (const [response, notice] of [
    [() => reply(401), /Sign in/],
    [() => reply(403), /Sign in/],
    [() => reply(503), /Could not refresh/],
    [() => reply(200, {}), /Could not refresh/],
    [() => reply(200, { counts: { provider: 99, queue: -1, knowledge_base: 0 } }), /Could not refresh/],
    [() => Promise.reject(new Error('Disconnected')), /Could not refresh/],
  ]) {
    respond = response;
    await refresh();
    assert.match(elements.chatTimeoutMessage.textContent, notice);
    assert.match(elements.chatTimeoutMessage.textContent, /previous counts/);
    assert.equal(elements['timeout-provider'].textContent, 2);
    assert.equal(elements['timeout-queue'].textContent, 3);
    assert.equal(attributes.has('aria-disabled'), false);
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
