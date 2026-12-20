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

export class SolveContainer extends DurableObject {
  async port() {
    const container = this.ctx.container;
    if (!container) throw new Error('No container is configured for this Durable Object');
    if (!container.running) {
      container.start({ image: container.images.base, enableInternet: false });
    }
    return container.getTcpPort(PORT);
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
