# ---- Stage 1: build the Python environment -------------------------------
# gcc/g++ live only here, as a fallback for any dependency without an arm64
# wheel. The runtime image copies the finished venv and never has a compiler
# (#677).
FROM python:3.11-slim-bookworm AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc g++ libffi-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

# Install from the lock file, not requirements.txt: requirements.txt has floor
# pins (e.g. >=), so an upstream release would otherwise reach the Pi at the
# next auto-update with no change on our side (#677, #636). Regenerate the lock
# with the command in its header whenever requirements.txt changes; CI fails
# if the two drift apart.
COPY requirements.lock.txt .
RUN pip install --upgrade pip setuptools wheel && \
    pip install --prefer-binary -r requirements.lock.txt

# ---- Stage 2: runtime ----------------------------------------------------
FROM python:3.11-slim-bookworm

# /opt/venv first on PATH, so `python` / `gunicorn` (including the cron jobs'
# `podman exec <container> python ...`) resolve to the copied venv.
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_PORT=8083 \
    # numpy/scipy BLAS backends default to one thread per core, which
    # multiplies memory/CPU pressure inside the memory-capped container on
    # the Pi (mem_limit in docker-compose.yml).
    # Analysis parallelism is governed by ANALYSIS_N_WORKERS instead.
    OPENBLAS_NUM_THREADS=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    NUMEXPR_NUM_THREADS=1

# libcairo2/libpango*/libgdk-pixbuf/shared-mime-info/fonts-dejavu-core were
# only needed by weasyprint (legacy CLI PDF export, removed from
# requirements.txt in #498 Phase 2).
# curl: HEALTHCHECK. libffi8: runtime library for cffi/cryptography.
# upgrade: the python base image lags Debian security updates by weeks; on
# 2026-12-11 it was missing fixes for glibc, zlib, PAM, util-linux and zstd
# (security audit 2026-12-11).
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends curl libffi8 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
# Fail the build, not the Pi, if the copied venv can't load its compiled deps.
RUN python -c "import flask, gunicorn, numpy, scipy, pandas, sklearn, cryptography, garth, anthropic"
# nice/ionice: CMD below and the cron jobs (#691).
RUN command -v nice && command -v ionice

WORKDIR /app

RUN mkdir -p data cache logs config htmlcov \
    && chmod 755 data cache logs config

COPY launch.py wsgi.py gunicorn.conf.py ./
COPY app/ ./app/
COPY src/ ./src/
COPY static/ ./static/
COPY templates/ ./templates/
COPY config/ ./config/
COPY cron/ ./cron/
COPY .env.example .

RUN useradd -m -u 1000 rideopt && chown -R rideopt:rideopt /app
USER rideopt

EXPOSE ${APP_PORT}

# /healthz answers without loading any data (#658); /api/status says
# "warming" until the services have loaded.
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:${APP_PORT}/healthz || exit 1

# Lowest best-effort I/O priority, so the Pi's interactive apps get the SD
# card first (#691). The rootless container can't get an io cgroup weight:
# the user slice only delegates cpu/memory/pids. -t: start gunicorn even
# if setting the priority fails. ionice execs gunicorn, so
# gunicorn is still PID 1 and gets podman's SIGTERM. The analysis process
# drops itself to the idle class (app/jobs/analysis_process.py).
CMD ["ionice", "-t", "-c2", "-n7", "gunicorn", "--config", "gunicorn.conf.py", "wsgi:app"]
