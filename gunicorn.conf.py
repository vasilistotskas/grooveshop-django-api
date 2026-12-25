"""Gunicorn configuration for the production ASGI deployment.

Runs the Channels ``ProtocolTypeRouter`` (``asgi:application``) under
gunicorn's process manager with uvicorn workers — one event loop per
worker process. Replaces the single-process daphne CMD whose lone
event loop meant any CPU-bound request stalled every concurrent
request, including the Kubernetes health probes (prod incident
2026-07-02: both pods failed readiness simultaneously under CPU load).

Worker count comes from ``WEB_CONCURRENCY`` so the deployment manifest
stays the single source of truth for per-pod capacity.
"""

import os
from pathlib import Path

# Resolved on first use, in a worker after it loaded the app: the master
# never loads Django (``gunicorn_worker``).
lazy from asgi import warm_up
lazy from core.db import pool_watch

# ``asgi:application`` and everything it imports live in ``src/``.
# Gunicorn adds these directories to ``sys.path`` before it loads the
# app, so this file does not depend on the image's ``PYTHONPATH``.
pythonpath = str(Path(__file__).resolve().parent / "src")

bind = "0.0.0.0:8000"
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
worker_class = "gunicorn_worker.GrooveshopUvicornWorker"

# UvicornWorker heartbeats via uvicorn's callback_notify, which runs
# on the worker's event loop — slow-but-yielding requests keep the
# heartbeat alive, while a genuinely wedged loop stops notifying and
# the master kills/restarts just that worker instead of Kubernetes
# restarting the whole pod.
timeout = 60
graceful_timeout = 30

# Passed through to uvicorn as timeout_keep_alive. Must outlive the
# Nuxt SSR undici pool's 30s client-side keep-alive so the client
# always closes idle connections first (avoids close/reuse races).
keepalive = 65

# No control socket (gunicornc runtime management, gunicorn 25.1+):
# unused here, and its default path ($HOME/.gunicorn/gunicorn.ctl)
# fails on the pod's read-only root filesystem with a boot-time
# "Control server error: [Errno 30] Read-only file system".
control_socket_disable = True

# Worker lifecycle events to stderr; per-request access logging stays
# off — Django logging owns the request trail.
errorlog = "-"
accesslog = None


# How long a worker may warm itself up before it takes requests
# (``asgi.warm_up``). Below ``timeout``: the worker sends the master no
# heartbeat meanwhile. Loading the app and this limit together stay well
# inside the 160 s the backend's startup probe allows a pod.
WARM_UP_LIMIT_SECONDS = 30


def post_worker_init(worker):
    """Runs in each worker after it loaded the app and before it accepts
    connections.

    A worker whose connection pool leaked every connection while the
    database answers ends itself, and the master starts a new one
    (``core.db.pool_watch``). Then the worker warms itself up."""
    pool_watch.watch.end_worker_when_stuck()
    worker.notify()
    warm_up.warm_up(worker.wsgi, WARM_UP_LIMIT_SECONDS)
