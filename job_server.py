#!/usr/bin/env python3
"""The roster solve service.

A solve is handed in, given an id, and collected when it is ready. That shape is
deliberate: a proxied Cloudflare zone cuts a request at 125 seconds, and a hard
month can take minutes, so nothing is answered inside one long request.

Endpoints
    GET  /health                 -> {"ok": true, "solver": "..."}
    POST /solve                  -> 202 {"jobId": "..."}
         body: {"config": {...}, "year": 2027, "month": 1, "seed": 202701,
                "fixedAssignments": [{"date": "2027-01-03", "code": "A",
                                      "doctorId": "d1"}]}
    GET  /solve/<jobId>          -> {"status": "running"|"done"|"error", ...}

fixedAssignments is optional. Omitted or empty, the solve is exactly what it was
before the field existed. When present, every entry is hard: the month comes back
containing it unchanged (rule 27 - the days already worked are not renegotiated)
and the rest is solved around it. An entry that cannot be placed is refused with
400 and a message naming the entry and the rule it breaks, so the client can say
which day and which doctor is the problem.

Nothing is stored beyond the process: a finished job is kept for a few minutes so
the client can collect it, then dropped.
"""

import json
import os
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cpsat_engine

# Bumped by hand when the engine image changes, so /health can prove which image
# is actually running. 21 Dec: added to prove the Workers Builds image route.
ENGINE_REVISION = 'rev-2026-12-21-b'

JOBS = {}
JOBS_LOCK = threading.Lock()
JOB_TTL_SECONDS = 600


def _prune():
    now = time.time()
    with JOBS_LOCK:
        for job_id, job in list(JOBS.items()):
            if job.get('finishedAt') and now - job['finishedAt'] > JOB_TTL_SECONDS:
                JOBS.pop(job_id, None)


def _run(job_id, payload):
    started = time.time()
    try:
        config = payload['config']
        year = int(payload['year'])
        month = int(payload['month'])
        seed = int(payload.get('seed') or (year * 100 + month))
        limit = float(payload.get('timeLimitSeconds') or 60.0)
        fixed = payload.get('fixedAssignments') or []
        result = cpsat_engine.solve(config, year, month, time_limit=limit,
                                    seed=seed, fixed=fixed)
        if fixed and result.get('status') not in ('OPTIMAL', 'FEASIBLE'):
            # The fixed days are already checked against the cover, the doctor's
            # own codes and the weekend rule, so a month that cannot be built with
            # them fails on something only the solve can see: rest, run length or
            # the numbers. Name them, so the head can drop one and retry.
            names = ', '.join(f"{item['date']} {item['code']} {item['doctorId']}"
                              for item in fixed)
            raise ValueError('the month cannot be built with the fixed days '
                             f'({names}): they clash with rest, run length or the '
                             'numbers')
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is None:
                return
            job['status'] = 'done'
            job['result'] = result
            job['solveSeconds'] = round(time.time() - started, 3)
            job['finishedAt'] = time.time()
    except Exception as error:  # noqa: BLE001 - the client is told, never crashed
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is not None:
                job['status'] = 'error'
                job['error'] = f'{type(error).__name__}: {error}'
                job['trace'] = traceback.format_exc()[-2000:]
                job['finishedAt'] = time.time()


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('content-type', 'application/json')
        self.send_header('content-length', str(len(body)))
        self.send_header('cache-control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - the stdlib names these
        _prune()
        if self.path == '/health':
            self._send(200, {'ok': True, 'solver': cpsat_engine.__name__,
                             'imageRevision': ENGINE_REVISION})
            return
        if self.path.startswith('/solve/'):
            job_id = self.path.split('/solve/', 1)[1]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job is None:
                    self._send(404, {'status': 'unknown'})
                    return
                if job['status'] == 'done':
                    self._send(200, {
                        'status': 'done',
                        'solveSeconds': job.get('solveSeconds'),
                        'result': job['result'],
                    })
                    return
                if job['status'] == 'error':
                    self._send(200, {
                        'status': 'error',
                        'error': job.get('error'),
                    })
                    return
            self._send(200, {'status': 'running'})
            return
        self._send(404, {'error': 'not found'})

    def do_POST(self):  # noqa: N802 - the stdlib names these
        if self.path != '/solve':
            self._send(404, {'error': 'not found'})
            return
        length = int(self.headers.get('content-length') or 0)
        raw = self.rfile.read(length) if length else b'{}'
        try:
            payload = json.loads(raw)
            if 'config' not in payload:
                raise ValueError('config is required')
            # Checked here, before a job exists, so a fixed day that cannot be
            # placed is refused with a 400 naming it instead of becoming a job
            # that fails a minute later.
            payload['fixedAssignments'] = cpsat_engine.normalize_fixed(
                payload['config'], int(payload['year']), int(payload['month']),
                payload.get('fixedAssignments'))
        except Exception as error:  # noqa: BLE001
            self._send(400, {'error': f'bad request: {error}'})
            return
        job_id = uuid.uuid4().hex
        with JOBS_LOCK:
            JOBS[job_id] = {'status': 'running', 'createdAt': time.time()}
        threading.Thread(target=_run, args=(job_id, payload), daemon=True).start()
        self._send(202, {'jobId': job_id})

    def log_message(self, fmt, *args):  # quiet: the platform keeps the logs
        return


def main():
    port = int(os.environ.get('PORT', '8788'))
    server = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    print(f'solve service on :{port}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
