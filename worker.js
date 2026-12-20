// The public face of the solve service.
//
// POST /solve       -> 202 {"jobId": "..."}   (the container runs the solve)
// GET  /solve/<id>  -> {"status": "running"} | {"status": "done", "result": {...}}
// GET  /health      -> {"ok": true}
//
// A solve is a job because a proxied zone cuts a request at 125 seconds. The
// container itself already answers in that shape, so the Worker forwards and
// does not hold a request open for a solve.

import { Container } from 'cloudflare:workers';

export class SolveContainer extends Container {
  defaultPort = 8788;
  // Short: the container sleeps as soon as a solve is collected, so the
  // allowance is spent on solves and not on idle time.
  sleepAfter = '60s';
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const container = env.SOLVE.get(env.SOLVE.idFromName('solve'));
    if (url.pathname === '/health') {
      return new Response(JSON.stringify({ ok: true }), {
        headers: { 'content-type': 'application/json' },
      });
    }
    if (url.pathname === '/solve' && request.method === 'POST') {
      const body = await request.text();
      const answer = await container.fetch('http://container/solve', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body,
      });
      return new Response(await answer.text(), {
        status: answer.status,
        headers: { 'content-type': 'application/json' },
      });
    }
    if (url.pathname.startsWith('/solve/') && request.method === 'GET') {
      const id = url.pathname.slice('/solve/'.length);
      const answer = await container.fetch(`http://container/solve/${id}`);
      return new Response(await answer.text(), {
        status: answer.status,
        headers: { 'content-type': 'application/json' },
      });
    }
    return new Response(JSON.stringify({ error: 'not found' }), {
      status: 404,
      headers: { 'content-type': 'application/json' },
    });
  },
};
