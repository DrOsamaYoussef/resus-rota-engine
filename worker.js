// The public face of the solve service.
//
// POST /solve       -> 202 {"jobId": "..."}   (the container runs the solve)
// GET  /solve/<id>  -> {"status": "running"} | {"status": "done", "result": {...}}
// GET  /health      -> {"ok": true}
// anything, while the container is not ready
//                   -> 503 {"status": "waking", "retryAfterSeconds": 5}
//
// A solve is a job because a proxied zone cuts a request at 125 seconds. The
// container itself already answers in that shape, so the Worker forwards and
// does not hold a request open for a solve.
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
        const probe = await port.fetch(new Request(`http://container/health`));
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

    const id = env.SOLVE.idFromName('solve');
    const upstream = await env.SOLVE.get(id).fetch(request);

    const headers = new Headers(upstream.headers);
    headers.delete('content-length');
    for (const [name, value] of Object.entries(cors)) headers.set(name, value);
    return new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers,
    });
  },
};
