# The Resus-Rota solve container: CP-SAT behind a job API.
# Build context is this repository's root.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PORT=8788

RUN pip install --no-cache-dir ortools==9.15.6755

WORKDIR /app
COPY cpsat_engine.py /app/cpsat_engine.py
COPY job_server.py /app/job_server.py

EXPOSE 8788
CMD ["python3", "/app/job_server.py"]
