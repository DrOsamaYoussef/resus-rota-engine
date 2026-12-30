// The public face of the solve service.
//
// POST /solve -> 202 {"jobId": "..."} (the container runs the solve)
// GET /solve/ -> {"status": "running"} | {"status": "done", "result": {...}}
// GET /health -> {"ok": true}
// anything, while the container is not ready
// -> 503 {"status": "waking", "retryAfterSeconds": 5}
//
// A solve is a job because a proxied zone cuts a request at 125 seconds. The
// container itself already answers in that shape, so the Worker forwards and
// does not hold a request open for a solve.
//
// 30 Dec, owner's order: the job's state lives in D1, not in the container's
// memory. The container was being recreated without a deploy (instance created
// 22:03:06 +03 with no new version since 21:24:52), and every job that was
// running when it went away came back as {"status":"unknown"} - a word the app
// cannot act on. Now the Worker writes the job when it starts and stores the
// result when it lands; a job whose container went away answers
// {"status":"failed","error":"container went away"} so the app knows to retry.
// The container is the executor; the Worker owns the record.
//
// 21 Dec: CORS for the web build. The native app needs none, but the site calls
// the same two endpoints from a browser origin. OPTIONS is answered here and
// never proxied, so a preflight cannot start a container and spend container
// time. The allowed origins are a fixed list - the site and localhost for
// development - never '*'.
//
// 21 Dec: rewritten to the documented Durable Object Container API. The old
// shape imported { Container } from 'cloudflare:workers', which this runtime
// does not export - the deploy failed with "does not provide an export named
// 'Container'" (code 10021). The documented shape is a DurableObject subclass
// that reaches the container through this.ctx.container, starts it with an
// image from ctx.container.images, and proxies HTTP through getTcpPort().

import { DurableObject } from 'cloudflare:workers';

const PORT = 8788;
const READY_BUDGET_MS = 30000;
const READY_POLL_MS = 500;
// How long the client is asked to wait when the container is not up yet. It is
// advisory: the app decides what to do with it, and it is never a solve answer.
const RETRY_AFTER_SECONDS = 5;

// The record the Worker keeps. One row per job, written when the container
// accepts it, updated when the answer lands. `result` is the container's own
// result object, stored as JSON so a finished month can be served without the
// container that built it.
const SCHEMA = `CREATE TABLE IF NOT EXISTS solve_jobs (
  id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  error TEXT,
  result TEXT
)`;

// A JSON answer with the CORS headers this request's origin is allowed, so a
// browser can read it. Nothing here ever throws: a throw reaches the edge as an
// error page with no CORS headers, which a browser can only report as a failed
// fetch - that is exactly how a deploy window used to look to the app.
function jsonAnswer(status, payload, cors, extra = {}) {
  const headers = new Headers(cors);
  headers.set('content-type', 'application/json');
  headers.set('cache-control', 'no-store');
  for (const [name, value] of Object.entries(extra)) headers.set(name, value);
  return new Response(JSON.stringify(payload), { status, headers });
}

// The container is starting, or was replaced by a rollout. The month is not
// refused and nothing is lost: the same request will work in a few seconds.
function waking(cors) {
  return jsonAnswer(503, { status: 'waking', retryAfterSeconds: RETRY_AFTER_SECONDS },
    cors, { 'retry-after': String(RETRY_AFTER_SECONDS) });
}

// Origins allowed to call the engine from a browser. Exact match, plus
// localhost/127.0.0.1 on any port so a dev build on a laptop works.
const ALLOWED_ORIGINS = ['https://rota.resuspass.com'];
const LOCAL_ORIGIN = /^http:\/\/(localhost|127\.0\.0\.1)(:\d{1,5})?$/;

function corsHeaders(request) {
  const origin = request.headers.get('Origin') || '';
  const allowed = ALLOWED_ORIGINS.includes(origin) || LOCAL_ORIGIN.test(origin);
  if (!allowed) return { Vary: 'Origin' };
  return {
    'Access-Control-Allow-Origin': origin,
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'content-type',
    'Access-Control-Max-Age': '86400',
    Vary: 'Origin',
  };
}

// The table is created by the code that uses it, once per isolate: no hand-run
// SQL, no migration step someone has to remember. IF NOT EXISTS makes it safe
// to run on every cold start.
let schemaReady = false;
async function ensureSchema(db) {
  if (schemaReady) return;
  await db.prepare(SCHEMA).run();
  schemaReady = true;
}

async function recordStart(db, jobId) {
  const now = Date.now();
  await db.prepare(
    'INSERT OR REPLACE INTO solve_jobs (id, status, created_at, updated_at, error, result) VALUES (?, ?, ?, ?, NULL, NULL)'
  ).bind(jobId, 'running', now, now).run();
}

async function recordDone(db, jobId, result) {
  await db.prepare('UPDATE solve_jobs SET status = ?, result = ?, updated_at = ? WHERE id = ?')
    .bind('done', JSON.stringify(result ?? {}), Date.now(), jobId).run();
}

async function recordFailed(db, jobId, reason) {
  await db.prepare('UPDATE solve_jobs SET status = ?, error = ?, updated_at = ? WHERE id = ?')
    .bind('failed', reason, Date.now(), jobId).run();
}

async function readJob(db, jobId) {
  try {
    return await db.prepare('SELECT status, result, error FROM solve_jobs WHERE id = ?')
      .bind(jobId).first();
  } catch (error) {
    console.error('solve_jobs read failed', error);
    return null;
  }
}

export class SolveContainer extends DurableObject {
  async port() {
    const container = this.ctx.container;
    if (!container) return null;
    if (!container.running) {
      // Start it and answer at once. Waiting here would hold the client silent for
      // the whole ready budget before telling it anything; a container that is not
      // running is a fact we already have, so the client hears "waking" in
      // milliseconds and can retry with its own timing. The next request finds it
      // running and waits for the port under the budget below.
      container.start({ image: container.images.base, enableInternet: false });
      return null;
    }
    const port = container.getTcpPort(PORT);
    const ready = await this.waitUntilListening(port);
    return ready ? port : null;
  }

  // A container that is running is not necessarily listening yet: the first
  // request after idle threw "The container is not listening in the TCP address
  // 10.0.0.1:8788" and every request after it succeeded. The probe below gives a
  // running container up to READY_BUDGET_MS to open the port, and returns null
  // when it does not, so the caller answers 503 instead of throwing. It only
  // reads /health, so a real request is never sent twice.
  async waitUntilListening(port) {
    const deadline = Date.now() + READY_BUDGET_MS;
    for (;;) {
      try {
        const probe = await port.fetch(new Request('http://container/health'));
        await probe.text();
        if (probe.ok) return true;
      } catch (error) {
        // not listening yet
      }
      if (Date.now() >= deadline) return false;
      await new Promise((resolve) => setTimeout(resolve, READY_POLL_MS));
    }
  }

  async fetch(request) {
    const cors = corsHeaders(request);
    const port = await this.port();
    if (!port) {
      // Not up inside the budget, or no container at all: say so in a shape the
      // client can read and retry, instead of letting the edge answer for us.
      return waking(cors);
    }
    // The container port speaks HTTP only: "Connecting to a container using HTTPS is
    // not currently supported; use HTTP instead. TLS is unnecessary anyway, as the
    // connection is already secure by default." So the scheme is rewritten before the
    // request is handed to the port, and everything else about it is left alone.
    const url = new URL(request.url);
    url.protocol = 'http:';
    try {
      return await port.fetch(new Request(url.toString(), request));
    } catch (error) {
      // It was listening a moment ago and stopped: a rollout, or a crash. The
      // client gets the same honest answer rather than a broken connection.
      console.error('container request failed', error);
      return waking(cors);
    }
  }
}

export default {
  async fetch(request, env) {
    const cors = corsHeaders(request);

    // Answered here, never forwarded: a preflight must not start a container.
    if (request.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: cors });
    }

    const url = new URL(request.url);
    const db = env.DB || null;
    if (db) {
      try {
        await ensureSchema(db);
      } catch (error) {
        // A record that cannot be written must not become a refused month: the
        // solve goes ahead exactly as before, and the miss is loud in the log.
        console.error('solve_jobs schema failed', error);
      }
    }

    const id = env.SOLVE.idFromName('solve');
    const proxy = () => env.SOLVE.get(id).fetch(request);
    const passThrough = async (upstream) => {
      const headers = new Headers(upstream.headers);
      headers.delete('content-length');
      for (const [name, value] of Object.entries(cors)) headers.set(name, value);
      return new Response(upstream.body, {
        status: upstream.status,
        statusText: upstream.statusText,
        headers,
      });
    };

    // GET /solve/<id>: the record answers first, before the container is asked.
    // A finished month is served from D1 and the container is never woken for it;
    // a job the container no longer knows is a named failure, not "unknown".
    const match = url.pathname.match(/^\/solve\/([A-Za-z0-9_-]{8,64})$/);
    if (request.method === 'GET' && match && db) {
      const jobId = match[1];
      const row = await readJob(db, jobId);
      if (row && row.status === 'done') {
        let result = {};
        try { result = JSON.parse(row.result || '{}'); } catch (error) { result = {}; }
        return jsonAnswer(200, { status: 'done', result }, cors);
      }
      if (row && row.status === 'failed') {
        return jsonAnswer(200, { status: 'failed', error: row.error || 'failed' }, cors);
      }
      const upstream = await proxy();
      let body = null;
      try { body = await upstream.clone().json(); } catch (error) { body = null; }
      if (body && body.status === 'done') {
        await recordDone(db, jobId, body.result);
        return passThrough(upstream);
      }
      if (body && body.status === 'failed') {
        await recordFailed(db, jobId, body.error || 'failed');
        return passThrough(upstream);
      }
      if (row && row.status === 'running' && (!body || body.status === 'unknown' || upstream.status === 404)) {
        // The job was accepted and the container that accepted it is gone. Name it.
        await recordFailed(db, jobId, 'container went away');
        return jsonAnswer(200, { status: 'failed', error: 'container went away' }, cors);
      }
      return passThrough(upstream);
    }

    const upstream = await proxy();

    // POST /solve: the container answers 202 with the id it minted. Record it
    // before the client can ask for it, so the first poll always finds a row.
    if (request.method === 'POST' && url.pathname === '/solve' && upstream.status === 202 && db) {
      try {
        const body = await upstream.clone().json();
        if (body && body.jobId) await recordStart(db, body.jobId);
      } catch (error) {
        console.error('solve_jobs start not recorded', error);
      }
    }

    return passThrough(upstream);
  },
};
