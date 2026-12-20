// The public face of the solve service.
//
// POST /solve       -> 202 {"jobId": "..."}   (the container runs the solve)
// GET  /solve/<id>  -> {"status": "running"} | {"status": "done", "result": {...}}
// GET  /health      -> {"ok": true}
//
// A solve is a job because a proxied zone cuts a request at 125 seconds. The
// container itself already answers in that shape, so the Worker forwards and
// does not hold a request open for a solve.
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

export class SolveContainer extends DurableObject {
  async port() {
    const container = this.ctx.container;
    if (!container) throw new Error('No container is configured for this Durable Object');
    if (!container.running) {
      container.start({ image: container.images.base, enableInternet: false });
    }
    const port = container.getTcpPort(PORT);
    await this.waitUntilListening(port);
    return port;
  }

  // A container that has just been started is not listening yet: the first
  // request after idle threw "The container is not listening in the TCP address
  // 10.0.0.1:8788" and every request after it succeeded. The probe below gives
  // the container up to READY_BUDGET_MS to open the port. It only reads /health,
  // so a real request is never sent twice; if the budget runs out the port is
  // still returned and the caller's own request reports the failure.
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
    const port = await this.port();
    // The container port speaks HTTP only: "Connecting to a container using HTTPS is
    // not currently supported; use HTTP instead. TLS is unnecessary anyway, as the
    // connection is already secure by default." So the scheme is rewritten before the
    // request is handed to the port, and everything else about it is left alone.
    const url = new URL(request.url);
    url.protocol = 'http:';
    return port.fetch(new Request(url.toString(), request));
  }
}

export default {
  async fetch(request, env) {
    const id = env.SOLVE.idFromName('solve');
    return env.SOLVE.get(id).fetch(request);
  },
};
