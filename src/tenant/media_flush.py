"""Flushes of the media-stream service's cached images: a tenant's, or
the copies of single files.

Both post to its ``/admin/cache/`` routes, guarded by
``x-internal-secret``, and both reach every replica.

* ``flush-tenant`` first re-reads the tenant feed
  (``src/tenant/internal.py``: ``suspendedSchemas``) and then drops the
  tenant's cached copies. media-stream refuses a suspended store's
  images by that state (503) before reading any cache, so the flush is
  what makes a suspension or a reactivation apply at once rather than at
  media-stream's next poll (``TENANT_DOMAINS_REFRESH_INTERVAL_MS``, 5
  minutes). The cache drop keeps a destroyed tenant's copies from
  outliving it, up to 180 days private, 360 days public.
* ``flush-files`` drops the copies of the files it names and no other:
  a removed profile photo's (``user.services.photo_removal``). Once it
  answered, no replica hands out a copy, so Cloudflare can be purged.

Both are called from a Celery task, so a slow or down media-stream never
blocks a request and transient failures retry. Fail-open by
configuration: with no internal URL/secret set the flush is skipped and
the cache expires by TTL.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

#: The most files one ``flush-files`` request may name; media-stream answers
#: 400 for more (``MAX_FLUSH_FILES`` in its ``admin-cache.controller.ts``).
MAX_FILES_PER_FLUSH = 50

_CONNECT_TIMEOUT_SECONDS = 5.0
#: A tenant flush answers once it swept the store's stored images: over a
#: minute for the 56,000 of the largest store.
_TENANT_FLUSH_TIMEOUT_SECONDS = 300.0
#: A flush of the most files takes about 4 s. One that cannot finish answers
#: 503, within 16 when a replica is silent (6) and the store of images hangs
#: (10). Giving up on a slower one is safe: the next try asks for it again.
_FILE_FLUSH_TIMEOUT_SECONDS = 20.0


def _post_flush(route: str, body: dict, *, timeout: float) -> bool:
    """POST one flush to media-stream. Returns True on success.

    Returns False (skip) when the internal URL/secret is unconfigured.
    Raises ``requests.RequestException`` on an HTTP/network failure so
    the calling Celery task's autoretry can act; the task, not this
    function, owns the eventual give-up + logging.
    """
    base = settings.MEDIA_STREAM_INTERNAL_URL
    secret = settings.MEDIA_STREAM_INTERNAL_SECRET
    if not base or not secret:
        logger.info(
            "media %s skipped for %s — MEDIA_STREAM_INTERNAL_URL/"
            "SECRET not configured",
            route,
            body["tenantSchema"],
        )
        return False

    response = requests.post(
        f"{base.rstrip('/')}/admin/cache/{route}",
        json=body,
        headers={"x-internal-secret": secret},
        timeout=(_CONNECT_TIMEOUT_SECONDS, timeout),
    )
    response.raise_for_status()
    logger.info("media %s ok for %s", route, body["tenantSchema"])
    return True


def flush_tenant_media(schema_name: str) -> bool:
    """Drop every copy media-stream keeps of a tenant's images; whether it
    was told (``_post_flush``)."""
    return _post_flush(
        "flush-tenant",
        {"tenantSchema": schema_name},
        timeout=_TENANT_FLUSH_TIMEOUT_SECONDS,
    )


def flush_media_files(schema_name: str, names: Sequence[str]) -> bool:
    """Drop the copies media-stream keeps of the files *names* (storage
    names, ``uploads/...``, at most ``MAX_FILES_PER_FLUSH``); whether it was
    told (``_post_flush``). Delete the files first: a copy asked for
    meanwhile would be made from them again."""
    return _post_flush(
        "flush-files",
        {"tenantSchema": schema_name, "files": list(names)},
        timeout=_FILE_FLUSH_TIMEOUT_SECONDS,
    )
