import os

bind = f"{os.getenv('BIND_HOST', '127.0.0.1')}:{os.getenv('APP_PORT', '8083')}"
workers = int(os.getenv('GUNICORN_WORKERS', '1'))
# gthread instead of a second worker process: a slow/blocked request (e.g. a
# hanging Strava call) no longer serializes every other request behind it,
# without doubling the base memory footprint the way a second process would
# on the Pi's memory-limited container.
worker_class = 'gthread'
threads = int(os.getenv('GUNICORN_THREADS', '4'))
# 600, not 60: with preload_app off, the worker builds the whole app (every
# service's caches, ~75MB of route JSON at 8k activities) before its first
# heartbeat. On the Pi that now takes minutes, and at 60s gunicorn killed each
# worker mid-boot forever (2026-10-25). Under gthread the main thread keeps
# heartbeating while requests run on the other threads, so this only bounds
# boot and a truly wedged worker, not slow requests.
timeout = int(os.getenv('GUNICORN_TIMEOUT', '600'))
keepalive = 5
accesslog = '-'
errorlog = '-'
loglevel = os.getenv('LOG_LEVEL', 'info').lower()
# Off: with a single worker, preloading only made the master hold its own
# ~220MB copy of the app (refcount writes defeat copy-on-write) on top of the
# worker's, inside the same container memory limit.
preload_app = False
# SIGTERM (podman stop/restart) waits this long for in-flight requests before
# the worker is killed. Gunicorn's default of 30s was longer than podman's
# stop timeout, so every restart ended in a SIGKILL (#690). Keep it under the
# container's --stop-timeout (30s, scripts/compose-up.sh).
graceful_timeout = int(os.getenv('GUNICORN_GRACEFUL_TIMEOUT', '20'))
# Recycle the worker about once a day, so whatever it accumulates (Python
# rarely returns freed heap to the OS) can't grow into the Pi's swap (#690).
# ~3,200 requests a day, nearly all the container healthcheck. Safe now that
# the full analysis runs in its own process (#657); the fetch, sync and
# backfill jobs still run as threads in the worker, so pre_request below
# holds the recycle off while one is running. GUNICORN_MAX_REQUESTS=0 turns
# recycling off.
max_requests = int(os.getenv('GUNICORN_MAX_REQUESTS', '3000'))
max_requests_jitter = int(os.getenv('GUNICORN_MAX_REQUESTS_JITTER', '300'))


def post_worker_init(worker):
    """Load the services in the background as soon as the worker is up (#658).

    Without this the first request (formerly the healthcheck) paid for the
    whole multi-minute cache load while holding a request thread.
    """
    try:
        worker.wsgi.container.start_background_init()
    except Exception as e:  # requests still initialise lazily
        worker.log.warning("Could not start service warm-up: %s", e)


def pre_request(worker, req):
    """Defer a max_requests recycle while a background job thread runs.

    Gunicorn counts the request (worker.nr) right after this hook and stops
    the worker once the count reaches max_requests. Holding the count just
    below the limit keeps the worker alive until the job finishes; the next
    request after that recycles it.
    """
    worker.log.debug("%s %s", req.method, req.path)
    if worker.nr < worker.max_requests - 1:
        return
    try:
        from app.jobs.job_state import any_job_running
        if any_job_running():
            worker.nr = worker.max_requests - 2
    except Exception:  # never fail a request over this
        pass
