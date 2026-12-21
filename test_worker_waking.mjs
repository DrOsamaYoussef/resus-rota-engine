// The test that matters: a request that arrives while the container is not
// ready must be answered with 503 {"status": "waking"} and the CORS headers for
// its origin - never an exception, which the edge would turn into an error page
// a browser can only report as a failed fetch - and it must be answered at once
// when the container is known to be down, not after the ready budget.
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
const BUDGET_MS = 300;
const source = readFileSync(new URL('./worker.js', import.meta.url), 'utf8');

const patched = source
  .replace("import { DurableObject } from 'cloudflare:workers';",
           'class DurableObject { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }')
  .replace('const READY_BUDGET_MS = 30000;', `const READY_BUDGET_MS = ${BUDGET_MS};`)
  .replace('const READY_POLL_MS = 500;', 'const READY_POLL_MS = 50;');
assert.notStrictEqual(patched, source, 'worker.js did not contain the constants to shorten');

const underTest = join(tmpdir(), `worker-under-test-${process.pid}.mjs`);
writeFileSync(underTest, patched);
const worker = await import(`file://${underTest}`);

// A container that starts stopped, like the real one, and whose port answers only
// when it is listening.
function container({ running, listening, diesOnRequest = false }) {
  const state = { running, started: 0 };
  const port = {
    async fetch(request) {
      const url = new URL(request.url);
      if (!listening) {
        throw new Error('The container is not listening in the TCP address 10.0.0.1:8788');
      }
      if (url.pathname === '/health') return new Response('{"ok":true}', { status: 200 });
      if (diesOnRequest) throw new Error('container stopped mid-request');
      return new Response(JSON.stringify({ status: 'done', echo: url.pathname }),
                          { status: 200, headers: { 'content-type': 'application/json' } });
    },
  };
  return {
    get running() { return state.running; },
    get started() { return state.started; },
    images: { base: 'image-ref' },
    start() { state.started += 1; state.running = true; },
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

function solveRequest(origin = ORIGIN) {
  return new Request('https://engine.resuspass.com/solve', {
    method: 'POST',
    headers: { 'content-type': 'application/json', Origin: origin },
    body: '{"config":{},"year":2027,"month":1}',
  });
}

async function timed(promise) {
  const started = Date.now();
  const response = await promise;
  return { response, ms: Date.now() - started };
}

const results = [];
async function check(name, fn) {
  try {
    await fn();
    results.push(['ok', name]);
  } catch (error) {
    results.push(['FAIL', name, error]);
  }
}

// 1. The container is down: the client hears "waking" at once, not after the
//    budget, and the container is started on the way.
await check('a container that is not running answers 503 immediately', async () => {
  const ctx = { container: container({ running: false, listening: false }) };
  const { env } = harness(ctx);
  const { response, ms } = await timed(worker.default.fetch(solveRequest(), env));
  assert.strictEqual(response.status, 503, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
  assert.strictEqual(response.headers.get('retry-after'), '5', 'retry-after');
  assert.deepStrictEqual(await response.json(), { status: 'waking', retryAfterSeconds: 5 }, 'body');
  console.log(`      answered in ${ms} ms, budget is ${BUDGET_MS} ms`);
  assert.ok(ms < BUDGET_MS / 2, `answered in ${ms} ms, which is not well under the ${BUDGET_MS} ms budget`);
  assert.strictEqual(ctx.container.started, 1, 'the container was started');
});

// 2. The budget path is still the backstop: running, but the port never opens.
await check('a running container whose port never opens answers 503 after the budget', async () => {
  const { env } = harness({ container: container({ running: true, listening: false }) });
  const { response, ms } = await timed(worker.default.fetch(solveRequest(), env));
  assert.strictEqual(response.status, 503, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
  assert.ok(ms >= BUDGET_MS, `answered in ${ms} ms, before the ${BUDGET_MS} ms budget could expire`);
});

// 3. A running, listening container is proxied unchanged, with CORS on the answer.
await check('a running container is proxied with CORS on its answer', async () => {
  const { env } = harness({ container: container({ running: true, listening: true }) });
  const response = await worker.default.fetch(
    new Request('https://engine.resuspass.com/solve/abc123', { headers: { Origin: ORIGIN } }), env);
  assert.strictEqual(response.status, 200, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
  assert.deepStrictEqual(await response.json(), { status: 'done', echo: '/solve/abc123' });
});

// 4. A request that arrives mid-rollout, after the port was ready, is the same 503.
await check('a container that dies mid-request answers the same 503', async () => {
  const { env } = harness({ container: container({ running: true, listening: true, diesOnRequest: true }) });
  const response = await worker.default.fetch(solveRequest(), env);
  assert.strictEqual(response.status, 503, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
});

// 5. No container configured at all is still an answer, not a throw.
await check('a missing container answers 503 rather than throwing', async () => {
  const { env } = harness({ container: null });
  const response = await worker.default.fetch(solveRequest(), env);
  assert.strictEqual(response.status, 503, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
});

// 6. A preflight is still answered here and never starts a container.
await check('OPTIONS is answered 204 and starts nothing', async () => {
  const ctx = { container: container({ running: false, listening: false }) };
  const { env } = harness(ctx);
  const response = await worker.default.fetch(new Request('https://engine.resuspass.com/solve', {
    method: 'OPTIONS',
    headers: { Origin: ORIGIN, 'access-control-request-method': 'POST' },
  }), env);
  assert.strictEqual(response.status, 204, 'status');
  assert.strictEqual(response.headers.get('access-control-allow-origin'), ORIGIN, 'allow-origin');
  assert.strictEqual(ctx.container.started, 0, 'container must not be started by a preflight');
});

// 7. An origin that is not allowed gets no allow-origin header, and still a 503.
await check('an unknown origin gets no allow-origin but still a 503', async () => {
  const { env } = harness({ container: container({ running: false, listening: false }) });
  const response = await worker.default.fetch(solveRequest('https://evil.example'), env);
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
