# Resus-Rota solve service

CP-SAT behind a job API. The app hands in a month, gets a job id, and collects
the answer; a proxied Cloudflare zone cuts a request at 125 seconds, so no
request ever waits for a solve.

## Files

- `cpsat_engine.py` - the solver (the audited version, unchanged).
- `job_server.py` - the job API the container runs:
  `POST /solve` -> 202 `{"jobId"}`; `GET /solve/<id>` -> `{"status":"running"}`
  then `{"status":"done","result":{...}}`; `GET /health`.
- `Dockerfile` - python 3.12 + ortools 9.15.6755.
- No CI file and no registry: Cloudflare's own build service (Workers Builds)
  builds this Dockerfile inside the account he already pays for.
- `wrangler.toml`, `worker.js` - the Cloudflare side, deploying from the image.
- `sample-request.json` - a real request body for a first test.

## Order

1. Push this repository to a Git host his Cloudflare account can connect
   (GitHub or GitLab). Nothing is made public.
2. In the Cloudflare dashboard: Workers & Pages -> the Worker -> Settings ->
   Builds -> connect that repository, production branch `main`, deploy command
   `npx wrangler deploy`. Workers Builds runs the build in Cloudflare's own
   environment, including the Dockerfile build ("Dockerfile builds can run in
   the Workers Builds environment" - Containers docs, Deploy Containers).
3. Push to main. The build publishes the image and rolls the container out.

4. Check it:

       curl -s https://HOST/health
       curl -s -X POST https://HOST/solve -H 'content-type: application/json' \
         --data @sample-request.json          # -> {"jobId":"..."}
       curl -s https://HOST/solve/<jobId>     # -> running, then done

The app then points at `https://HOST/solve` through `--dart-define=ENGINE_URL`.
With no ENGINE_URL the app uses its device engine and marks the month
provisional, so the service being down never stops a department working.
