# Campaign app image: the FastAPI control plane (api/) and the job worker (wse.app.worker).
#
#   docker build -t wse-campaign-app:local .
#   docker compose up -d          (PostgreSQL + Redis + migrations + API + worker; see docker-compose.yml)
#
# The same image runs every role; the command picks it:
#   API      uvicorn api.main:app --host 0.0.0.0 --port 8000   (default CMD; compose publishes it on 127.0.0.1 only)
#   worker   python -m wse.app.worker
#   migrate  alembic upgrade head
#
# Only runtime dependencies are installed (requirements.txt + requirements-app.txt, no test or lint tools).
# Every binary dependency ships manylinux wheels for x86_64 and aarch64, so no compiler is needed.
# The build context is filtered by .dockerignore and the COPY lines below are an allowlist: private data
# (data/), .env files, tests, node_modules and Git metadata never enter the image.

# python:3.12-slim, pinned to a patch release and Debian 13 (trixie).
FROM python:3.12.16-slim-trixie

# WSE_DOTENV="": configuration comes from the environment only (compose passes .env through env_file),
# never from a file inside the image. WSE_DATA_DIR: default SQLite location when DATABASE_URL is unset
# (mount a volume there); compose uses PostgreSQL.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    WSE_DOTENV="" \
    WSE_DATA_DIR=/data

# Unprivileged runtime user with a fixed uid/gid (volume permissions stay predictable).
RUN groupadd --system --gid 10001 wse \
    && useradd --system --uid 10001 --gid wse --create-home --home-dir /home/wse --shell /usr/sbin/nologin wse \
    && mkdir -p /data \
    && chown wse:wse /data

WORKDIR /app

# Dependencies first, so code changes do not invalidate the (slow) install layer.
COPY requirements.txt requirements-app.txt ./
RUN python -m pip install -r requirements.txt -r requirements-app.txt

# Application code (read-only for the runtime user: files stay owned by root).
COPY alembic.ini ./
COPY wse/ ./wse/
COPY api/ ./api/
COPY cf-worker/ ./cf-worker/
COPY scripts/deploy_preview_cf.py ./scripts/deploy_preview_cf.py
# COPY keeps the checkout's file modes; a checkout made with a private umask (077) has owner-only files, which the
# runtime user could not read, so the engine would not start. Read access only: the files stay owned by root.
RUN chmod -R a+rX /app

USER wse:wse

EXPOSE 8000

# /api/health is public (no token). It answers ok=true only when the database is reachable.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import json, sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4); sys.exit(0 if json.load(r).get('ok') is True else 1)"]

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
