"""Warms a server worker up before it takes its first request.

Django loads the URL configuration, and with it every view, serializer and
filter (475 modules in December 2026), when a process answers its first
request. A pod runs several workers on one socket and the startup probe is
one request, so it warmed one worker, and the first visitor to reach another
waited for the whole load: 2 to 5 seconds on 25 December 2026, more while the
pods of a rollout start together, and every request beside it waited too.

So each worker loads the URL configurations and then answers a few public
reads of one store to itself, through the whole application. That also opens
the first database connections and fills what the first use of a middleware,
a serializer or a query fills. Gunicorn calls this before the worker accepts
connections (``gunicorn.conf.py``): until then the socket's other workers, or
its backlog, hold the requests, so no probe has to know about it.

The worker starts whatever becomes of it. A warm-up that raises (no database)
or runs out of time, which stops it at its next read, is a WARNING here. A
read the store answers with a 500 is not: the warm-up goes on, and Django logs
it as it does a visitor's, an ERROR of ``django.request``, which alerts and
fails a deploy's smoke check. The last line counts the reads not answered 200.

A deployment with no store (a new database) loads the URL configurations only,
and a store with no products, posts or pages answers its empty lists. A feature
the store has off is not read: its refusal in the log means that a client of
ours calls what the store does not serve, and alerts.

The reads carry the correlation id ``warm-up``, which tells their access
lines from a visitor's. They send nothing that marks a visit: no consent, no
storefront token, no search text, so no view count, ad event or search row
comes of them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any

from asgiref.typing import ASGI3Application
from django import db
from django.conf import settings
from django.urls import get_resolver

from tenant.features import effective_features
from tenant.models import Tenant, TenantDomain

logger = logging.getLogger(__name__)

CORRELATION_ID = "warm-up"


def warm_up(application: ASGI3Application, limit_seconds: float) -> None:
    """Returns when the worker is warm, or after ``limit_seconds``.

    The work runs on a thread of its own, because nothing else bounds an
    import or a query from outside.
    """
    out_of_time = threading.Event()
    thread = threading.Thread(
        target=_run,
        args=(application, out_of_time),
        name="warm-up",
        daemon=True,
    )
    thread.start()
    thread.join(limit_seconds)
    if thread.is_alive():
        out_of_time.set()
        logger.warning(
            "The warm-up ran out of its %g s; this worker starts without the "
            "rest of it.",
            limit_seconds,
        )


def _run(application: ASGI3Application, out_of_time: threading.Event) -> None:
    started = time.monotonic()
    reads = None
    try:
        for urlconf in (settings.ROOT_URLCONF, settings.PUBLIC_SCHEMA_URLCONF):
            # Reading it imports the URL configuration and all it includes.
            _ = get_resolver(urlconf).reverse_dict
        store = _store()
        if store is not None:
            reads = _StoreReads(application, *store, out_of_time)
            asyncio.run(reads.run())
    except Exception:
        logger.warning(
            "The warm-up failed; this worker starts without the rest of it.",
            exc_info=True,
        )
        return
    if out_of_time.is_set():
        # ``warm_up`` logged that the rest was left out.
        return
    logger.info(
        "Warm-up done in %.1f s: %d reads, %d not answered 200.",
        time.monotonic() - started,
        reads.sent if reads else 0,
        reads.not_ok if reads else 0,
    )


def _store() -> tuple[str, dict[str, bool]] | None:
    """The oldest active store with a primary domain: that domain, and which
    of its features are on."""
    try:
        domain = (
            TenantDomain.objects.filter(
                is_primary=True, tenant__in=Tenant.objects.active()
            )
            .select_related("tenant")
            .order_by("tenant_id")
            .first()
        )
        if domain is None:
            return None
        return domain.domain, effective_features(domain.tenant)
    finally:
        db.connection.close()


class _StoreReads:
    """What a page of the storefront reads, one after the other."""

    def __init__(
        self,
        application: ASGI3Application,
        host: str,
        features: dict[str, bool],
        out_of_time: threading.Event,
    ) -> None:
        self._application = application
        self._host = host
        self._features = features
        self._out_of_time = out_of_time
        self.sent = 0
        self.not_ok = 0

    async def run(self) -> None:
        await self._get("/api/v1/settings/public")
        if self._features["catalogue"]:
            details = [""]
            if self._features["product_reviews"]:
                details.append("/reviews")
            await self._list_and_first("/api/v1/product", details)
        if self._features["blog"]:
            details = ["", "/related_posts"]
            if self._features["blog_comments"]:
                details.append("/comments")
            await self._list_and_first("/api/v1/blog/post", details)
        published = await self._get("/api/v1/builder/published")
        if published and published["pages"]:
            key = published["pages"][0]["key"]
            await self._get(f"/api/v1/builder/published/{key}")

    async def _list_and_first(self, path: str, details: list[str]) -> None:
        listing = await self._get(path)
        if listing and listing["results"]:
            first = listing["results"][0]["id"]
            for detail in details:
                await self._get(f"{path}/{first}{detail}")

    async def _get(self, path: str) -> Any:
        """The JSON body, or ``None`` when the answer is not a 200 or the
        time is up."""
        if self._out_of_time.is_set():
            return None
        self.sent += 1
        status = None
        body = bytearray()
        request_sent = False

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            # The handler listens for a disconnect, and this client stays.
            return await asyncio.get_running_loop().create_future()

        async def send(message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            else:
                body.extend(message.get("body", b""))

        await self._application(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "https",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "root_path": "",
                "headers": [
                    (b"host", self._host.encode()),
                    # What the ingress adds: without it the answer is a
                    # redirect to HTTPS (SECURE_PROXY_SSL_HEADER).
                    (b"x-forwarded-proto", b"https"),
                    (b"x-correlation-id", CORRELATION_ID.encode()),
                ],
                "client": ("127.0.0.1", 0),
                "server": ("127.0.0.1", 0),
                "extensions": {},
            },
            receive,
            send,
        )
        if status != 200:
            self.not_ok += 1
            return None
        return json.loads(body)
