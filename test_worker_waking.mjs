// The test that matters: a request that arrives while the container is not
// listening must be answered with 503 {"status": "waking"} and the CORS headers
// for its origin - never an exception, which the edge would turn into an error
// page a browser can only report as a failed fetch.
//
// Run with: node test_worker_waking.mjs
//
// worker.js imports 'cloudflare:workers', which only exists inside Cloudflare, so
// the test loads the real file with that one import replaced by a stub and the
// readiness budget shortened, then drives the real fetch handlers with a fake
// container.

import { readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import assert from 'node:assert';

const ORIGIN = 'https://rota.resuspass.com';
const source = readFileSync(new URL('./worker.js', import.meta.url), 'utf8');

const patched = source
  .replace("import { DurableObject } from 'cloudflare:workers';",
           'class DurableObject { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }')
  .replace('const READY_BUDGET_MS = 30000;', 'const READY_BUDGET_MS = 300;')
  .replace('const READY_POLL_MS = 500;', 'const READY_POLL_MS = 50;');
assert.notStrictEqual(patched, source, 'worker.js did not contain the constants to shorten');

const underTest = join(tmpdir(), `worker-under-test-${process.pid}.mjs`);
writeFileSync(underTest, patched);
const worker = await import(`file://${underTest}`);

function container({ listening, diesOnRequest = false }) {
  const port = {
    async fetch(request) {
      const url = new URL(request.url);
      if (!listening) throw new Error('The container is not listening in the TCP address 10.0.0.1:8788');
      if (url.pathname === '/health') return new Response('{"ok":true}', { status: 200 });
      if (diesOnRequest) throw new Error('container stopped mid-request');
      return new Response(JSON.stringify({ status: 'done', echo: url.pathname }),
                          { status: 200, headers: { 'content-type': 'application/json' } });
    },
  };
  return {
    running: listening,
    images: { base: 'image-ref' },
    started: 0,
    start() { this.started += 1; },
    getTcpPort() { return port; },
  };
}

function harness(ctx) {
  const instance = new worker.SolveContainer(ctx, {});
  const env = {
    SOLVE: {
      idFromName: (name) => ({ name }),
      get: () => ({ fetch: (request) => instance.fetch(request) }),
    },
  };
  return { instance, env };
}

async function call(env, request) {
  return worker.default.fetch(request, env);
}

const results = [];
function check(name, fn) {
  return fn().then(() => results.push(['ok', name]),
                   (error) => results.push(['FAIL', name, error]));
}

// 1. The defect: container not listening -> an honest 503 the browser can read.
await check('not listening answers 503 waking with CORS and Retry-After', async () => {
  const { env } = harness({ container: container({ listening: false }) });
  const response = await call(env, new Request('https://engine.resuspass.com/solve', {
    method: 'POST',
    headers: { 'content-type': 'application/json', Origin: ORIGIN },
    body: '{"config":{},"year":2027,"month":1}',
  }));
  assert.strictEqual(response.status, 503, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
  assert.strictEqual(response.headers.get('retry-after'), '5', 'retry-after');
  const body = await response.json();
  assert.deepStrictEqual(body, { status: 'waking', retryAfterSeconds: 5 }, 'body');
});

// 2. A request that arrives mid-rollout, after the port was ready, is the same.
await check('a container that dies mid-request answers the same 503', async () => {
  const { env } = harness({ container: container({ listening: true, diesOnRequest: true }) });
  const response = await call(env, new Request('https://engine.resuspass.com/solve', {
    method: 'POST',
    headers: { 'content-type': 'application/json', Origin: ORIGIN },
    body: '{}',
  }));
  assert.strictEqual(response.status, 503, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
});

// 3. No container configured at all is still an answer, not a throw.
await check('a missing container answers 503 rather than throwing', async () => {
  const { env } = harness({ container: null });
  const response = await call(env, new Request('https://engine.resuspass.com/solve', {
    method: 'POST',
    headers: { 'content-type': 'application/json', Origin: ORIGIN },
    body: '{}',
  }));
  assert.strictEqual(response.status, 503, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
});

// 4. A healthy container is proxied unchanged, with CORS on the answer.
await check('a listening container is proxied with CORS on its answer', async () => {
  const { env } = harness({ container: container({ listening: true }) });
  const response = await call(env, new Request('https://engine.resuspass.com/solve/abc123', {
    headers: { Origin: ORIGIN },
  }));
  assert.strictEqual(response.status, 200, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
  assert.deepStrictEqual(await response.json(), { status: 'done', echo: '/solve/abc123' });
});

// 5. A preflight is still answered here and never starts a container.
await check('OPTIONS is answered 204 and starts nothing', async () => {
  const ctx = { container: container({ listening: false }) };
  const { env } = harness(ctx);
  const response = await call(env, new Request('https://engine.resuspass.com/solve', {
    method: 'OPTIONS',
    headers: { Origin: ORIGIN, 'access-control-request-method': 'POST' },
  }));
  assert.strictEqual(response.status, 204, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
  assert.strictEqual(ctx.container.started, 0, 'container must not be started by a preflight');
});

// 6. An origin that is not allowed gets no allow-origin header, and still a 503.
await check('an unknown origin gets no allow-origin but still a 503', async () => {
  const { env } = harness({ container: container({ listening: false }) });
  const response = await call(env, new Request('https://engine.resuspass.com/solve', {
    method: 'POST',
    headers: { 'content-type': 'application/json', Origin: 'https://evil.example' },
    body: '{}',
  }));
  assert.strictEqual(response.status, 503, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), null, 'allow-origin');
});

let failed = 0;
for (const [state, name, error] of results) {
  console.log(`${state}  ${name}`);
  if (error) {
    failed += 1;
    console.log(`      ${error.message}`);
  }
}
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
