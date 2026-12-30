#!/usr/bin/env python3
"""The roster solve service.

A solve is handed in, given an id, and collected when it is ready. That shape is
deliberate: a proxied Cloudflare zone cuts a request at 125 seconds, and a hard
month can take minutes, so nothing is answered inside one long request.

Endpoints
    While the container is not ready the Worker in front of it answers
    503 {"status": "waking", "retryAfterSeconds": 5} with Retry-After, so a
    request that arrives during a rollout is told to wait rather than failing
    as a broken connection. Nothing here answers that: it never reaches us.

    GET  /health                 -> {"ok": true, "solver": "...",
                                    "imageRevision": "...",
                                    "sourceDigest": "..."}
    POST /solve                  -> 202 {"jobId": "..."}
         body: {"config": {...}, "year": 2027, "month": 1, "seed": 202701,
                "fixedAssignments": [{"date": "2027-01-03", "code": "A",
                                      "doctorId": "d1"}]}
    GET  /solve/<jobId>          -> {"status": "running"|"done"|"error", ...}

surplus is optional too: {"distributable": ["C"], "order": [{"code": "C",
"weekday": 5}]}. The engine places capacity - cover posts on those day/code pairs
in that order (weekday 1 = Monday to 7 = Sunday), then on the thinnest-covered
days, and the solver only decides who works them. Absent, no surplus is placed
and the month is cover only.

overtime is optional: {"days": [...]} or {"perDoctor": {doctorId: shifts}},
never both, plus an acceptPercent that is carried and not read. It is the
overtime card of rule 26 (setting S26): it adds capacity only when the doctors'
numbers fall short of the cover, and a month that still cannot cover its posts
comes back with those posts named in "uncovered" rather than with a doctor
quietly past his number.

fixedAssignments is optional. Omitted or empty, the solve is exactly what it was
before the field existed. When present, every entry is hard: the month comes back
containing it unchanged (rule 27 - the days already worked are not renegotiated)
and the rest is solved around it. An entry that cannot be placed is refused with
400 and a message naming the entry and the rule it breaks, so the client can say
which day and which doctor is the problem.

Nothing is stored beyond the process: a finished job is kept for a few minutes so
the client can collect it, then dropped.
"""

import hashlib
import json
import os
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cpsat_engine

# What /health reports as the image it is running. It is the value the build hands
# in, never a string kept here: a label someone has to remember to bump reads the
# same for two different engines, which is worse than no label at all. With none
# handed in it says unknown, and sourceDigest below still tells two images apart.
ENGINE_REVISION = (os.environ.get('ENGINE_REVISION') or '').strip() or 'unknown'


def _source_digest():
    """A fingerprint of the two files this process runs.

    Taken from the code being served, so it cannot drift from it: two images with
    different engines have different digests even when neither was given a name.
    """
    digest = hashlib.sha256()
    for path in (os.path.abspath(cpsat_engine.__file__),
                 os.path.abspath(__file__)):
        with open(path, 'rb') as handle:
            digest.update(handle.read())
    return digest.hexdigest()[:12]


SOURCE_DIGEST = _source_digest()


def _engine_digest():
    """The engine file's own fingerprint.

    sourceDigest covers the engine and this server together, which is right for
    telling two images apart and wrong for the question the app asks: is the
    engine on my phone the engine on the server? That question is about one file,
    so it gets its own answer, taken from the code being served.
    """
    with open(os.path.abspath(cpsat_engine.__file__), 'rb') as handle:
        return hashlib.sha256(handle.read()).hexdigest()[:12]


ENGINE_DIGEST = _engine_digest()


def health_payload():
    """What GET /health answers: the engine, the revision it was built from, the
    fingerprint of the code answering, and the engine file's own digest so the app
    can prove its own engine is the same one before it builds a month offline."""
    return {'ok': True, 'solver': cpsat_engine.__name__,
            'imageRevision': ENGINE_REVISION, 'sourceDigest': SOURCE_DIGEST,
            'engineDigest': ENGINE_DIGEST}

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
        surplus = payload.get('surplus') or {}
        overtime = payload.get('overtime') or None
        # previousFamily is gone from the engine's API by the head's decision of
        # 30 December 2026: the family reaches the engine through lastShift, and a
        # parameter nobody sets is a trap. This server used to normalise it and
        # hand it to solve(), which no longer takes it - every POST answered 400
        # and the deploy was rolled back. A client that still sends it is ignored
        # rather than refused, so an older app build keeps working.
        # Rule 16: the month before is read, not typed. The app sends the nights
        # each doctor carried and the last shift he worked in the previous month.
        # This server read neither, so every month solved here started from
        # nothing: the fairness total ignored the carry and a night run that
        # crossed the month read as two separate runs.
        carried_nights = payload.get('carriedNights') or None
        last_shift = payload.get('lastShift') or None
        result = cpsat_engine.solve(config, year, month, time_limit=limit,
                                    seed=seed, fixed=fixed, surplus=surplus,
                                    overtime=overtime,
                                    carried_nights=carried_nights,
                                    last_shift=last_shift)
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
            self._send(200, health_payload())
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
            cpsat_engine.validate_config(payload['config'])
            # Checked here, before a job exists, so a fixed day that cannot be
            # placed is refused with a 400 naming it instead of becoming a job
            # that fails a minute later.
            payload['fixedAssignments'] = cpsat_engine.normalize_fixed(
                payload['config'], int(payload['year']), int(payload['month']),
                payload.get('fixedAssignments'))
            # The surplus placement is arithmetic, not a search: checked here too,
            # so a bad code or a weekday outside 1-7 is a 400 naming it.
            payload['surplus'] = payload.get('surplus') or {}
            cpsat_engine.plan_surplus(payload['config'], int(payload['year']),
                                      int(payload['month']), payload['surplus'])
            # A doctor's start date, his absence ranges and the overtime card are
            # checked here too, so a card that names an unknown doctor or a day
            # outside the month is a 400 naming it, not a job that fails a minute
            # later.
            cpsat_engine.normalize_availability(payload['config'],
                                                int(payload['year']),
                                                int(payload['month']))
            payload['overtime'] = cpsat_engine.normalize_overtime(
                payload['config'], int(payload['year']), int(payload['month']),
                payload.get('overtime'))
            cpsat_engine.normalize_family_boundary(payload['config'])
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
