"""What a purge names one by one: storefront pages or page-builder documents
that wait, per store, for the next batched purge (``core.cache.invalidation``)."""

from __future__ import annotations

import logging
from collections.abc import Iterable

from django.conf import settings
from django.core import cache as django_cache

from core.cache import invalidation
from core.cache_backend import REDIS_UNAVAILABLE

logger = logging.getLogger(__name__)

#: The storefront takes at most this many names in one purge
#: (``server/api/admin/cache/purge.post.ts``).
BATCH = 64


class PurgeQueue:
    """The names ``surface`` still has to purge, in a set of the store's own
    cache under ``key``."""

    def __init__(self, key: str, surface: str) -> None:
        self.key = key
        self.surface = surface

    def add(self, names: Iterable[str]) -> None:
        """Hand ``names`` to the next batched purge. Never raises: the write
        that changed them succeeded."""
        ordered = sorted(set(names))
        if not ordered:
            return
        try:
            try:
                django_cache.cache.add_to_set(
                    self.key,
                    ordered,
                    timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS,
                )
            except REDIS_UNAVAILABLE as exc:
                # The surface goes with them and after them: its purge is
                # what claims the names.
                invalidation.add_names_later(
                    {
                        self.key: ordered,
                        invalidation._PENDING_KEY: [self.surface],
                    },
                    exc,
                )
            else:
                invalidation.mark_surface_stale(self.surface)
        except Exception:
            logger.exception(
                "%s could not be queued for a purge of %s; their cached "
                "pages stay until the TTL",
                ordered,
                self.surface,
            )

    def claim(self) -> list[list[str]]:
        """What waits, claimed, with what an earlier purge left in flight, in
        batches the storefront takes; :meth:`settle` drops a purged one."""
        names = sorted(
            django_cache.cache.claim_set(
                self.key, timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS
            )
        )
        return [
            names[start : start + BATCH]
            for start in range(0, len(names), BATCH)
        ]

    def settle(self, batch: list[str]) -> None:
        """``batch`` was purged: drop it from the claim."""
        django_cache.cache.settle_claim(self.key, batch)
