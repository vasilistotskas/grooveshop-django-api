from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

# The default backend is core.cache_backend.CustomCache (see CACHES) —
# the proxy delegates its raw-key helpers (keys/delete_raw_keys/
# clear_by_prefixes) to it.
from django.core.cache import cache as cache_instance
from django.db import connection
lazy from django.contrib.auth.models import AbstractBaseUser

from core.cache import edge as edge_cache
from core.cache import gateway as gateway_client
from core.cache import nuxt as nuxt_client
from core.cache.backends import Backend, PurgeFailure
from core.cache.protected import filter_protected
from core.cache.registry import (
    CacheSurface,
    expand_with_related,
    get_surface,
    iter_surfaces,
)
from core.cache.surfaces import NUXT_ROUTE_PREFIX, nuxt_routes
from core.retry import TRANSIENT_NETWORK_ERRORS
lazy from core.cache.models import CachePurgeLog
lazy from core.cache.queue import PurgeQueue

logger = logging.getLogger(__name__)


@dataclass
class SurfaceResult:
    code: str
    django_matched: int = 0
    django_deleted: int = 0
    django_blocked: int = 0
    nuxt_matched: int = 0
    nuxt_deleted: int = 0
    nuxt_blocked: int = 0
    nuxt_error: str | None = None
    django_error: str | None = None
    gateway_removed: int = 0
    gateway_error: str | None = None
    #: What a later purge can still do, and what none can, by the names
    #: ``CacheService.purge`` takes: ``products:nuxt``, or the whole surface
    #: when Django's cache failed, since the others fill theirs from it.
    owed: set[str] = field(default_factory=set)
    refused: set[str] = field(default_factory=set)

    @property
    def total_deleted(self) -> int:
        return self.django_deleted + self.nuxt_deleted


@dataclass
class PurgeReport:
    surfaces: list[SurfaceResult] = field(default_factory=list)
    dry_run: bool = False

    @property
    def total_django(self) -> int:
        return sum(s.django_deleted for s in self.surfaces)

    @property
    def total_nuxt(self) -> int:
        return sum(s.nuxt_deleted for s in self.surfaces)

    @property
    def total_gateway(self) -> int:
        return sum(s.gateway_removed for s in self.surfaces)

    @property
    def total_deleted(self) -> int:
        return self.total_django + self.total_nuxt

    @property
    def total_blocked(self) -> int:
        return sum(s.django_blocked + s.nuxt_blocked for s in self.surfaces)

    @property
    def total_django_matched(self) -> int:
        return sum(s.django_matched for s in self.surfaces)

    @property
    def total_nuxt_matched(self) -> int:
        return sum(s.nuxt_matched for s in self.surfaces)

    @property
    def django_headline(self) -> int:
        """The Django figure to show the operator.

        A dry run deletes nothing, so ``django_deleted`` is always 0 —
        which made "Dry run: 0 Django keys would be removed" the answer
        to every dry run ever performed, defeating the only thing a dry
        run is for. The count it actually produced was sitting in
        ``django_matched`` and reached nobody outside the audit
        record's ``detail`` blob.
        """
        return self.total_django_matched if self.dry_run else self.total_django

    @property
    def nuxt_headline(self) -> int:
        """The Nuxt figure to show the operator — see django_headline."""
        return self.total_nuxt_matched if self.dry_run else self.total_nuxt

    @property
    def failed_surfaces(self) -> list[SurfaceResult]:
        """Surfaces where some backend refused, in any tier."""
        return [
            s
            for s in self.surfaces
            if s.django_error or s.nuxt_error or s.gateway_error
        ]


def _targets(names: list[str], *, include_related: bool) -> dict[str, set[str]]:
    """The surfaces to purge, each with the backends to ask: all of them for
    a surface's code, which brings its related ones, and one for a name like
    ``products:gateway``, which comes alone."""
    codes = [name for name in names if ":" not in name]
    if include_related:
        codes = expand_with_related(codes)
    targets: dict[str, set[str]] = {code: set(Backend) for code in codes}
    for name in names:
        code, _, backend = name.partition(":")
        if backend:
            targets.setdefault(code, set()).add(backend)
    return targets


def _documents_last(codes: Iterable[str]) -> list[str]:
    """``codes`` with the surfaces that purge the page builder's documents
    last. The data a page is built from goes first: a page rendered between
    the two purges would read the cache that is still stale and store it
    again."""

    def purges_documents(code: str) -> bool:
        try:
            return get_surface(code).builder_documents is not None
        except KeyError:
            return False

    return sorted(codes, key=purges_documents)


class CacheService:
    """Top-level cache management API used by admin views, management
    commands, signals, and tests.

    The service layers two responsibilities: it asks each ``CacheSurface``
    for its key patterns, then delegates to the Django cache backend or
    the Nuxt purge endpoint to run the actual UNLINK. Protected keys
    (throttle counters, sessions, queues) are filtered out *after*
    SCAN so a misregistered surface can never wipe security state.
    """

    @staticmethod
    def count(codes: Iterable[str]) -> dict[str, int]:
        result: dict[str, int] = {}
        for code in codes:
            try:
                surface = get_surface(code)
            except KeyError:
                continue
            count = 0
            for pattern in surface.django_patterns:
                count += len(cache_instance.keys(pattern))
            result[code] = count
        return result

    @staticmethod
    def purge(
        codes: Iterable[str],
        *,
        dry_run: bool = False,
        actor: AbstractBaseUser | None = None,
        include_related: bool = True,
    ) -> PurgeReport:
        """Purge the surfaces ``codes`` name (:func:`_targets`). A backend
        no connection can be made to is left out for the rest of the purge."""
        report = PurgeReport(dry_run=dry_run)
        names = list(codes)
        targets = _targets(names, include_related=include_related)

        purged_pages = False
        unreachable: dict[Backend, Any] = {}
        for code in _documents_last(targets):
            try:
                surface = get_surface(code)
            except KeyError:
                logger.warning("Skipping unknown cache surface: %s", code)
                continue

            backends = targets[code]
            result = CacheService._purge_surface(
                surface,
                dry_run=dry_run,
                backends=backends,
                unreachable=unreachable,
            )
            report.surfaces.append(result)
            # A repeat (it names its backend) purges the edge again only for
            # pages the storefront dropped this time.
            if Backend.DJANGO in backends or (
                Backend.NUXT in backends and not result.nuxt_error
            ):
                purged_pages = purged_pages or any(
                    pattern.startswith(NUXT_ROUTE_PREFIX)
                    for pattern in surface.nuxt_patterns
                )

        # The rendered pages Nitro just dropped are also cached at the
        # Cloudflare edge, which refetches them from Nitro once purged.
        if purged_pages and not dry_run:
            edge_cache.schedule_purge()

        # A repeat that did nothing adds nothing to the row it repeats.
        owed = {name for result in report.surfaces for name in result.owed}
        if owed != set(names) or not all(":" in name for name in names):
            CacheService._log_audit(report, actor=actor)
        return report

    @staticmethod
    def _purge_surface(
        surface: CacheSurface,
        *,
        dry_run: bool,
        backends: set[str],
        unreachable: dict[Backend, Any],
    ) -> SurfaceResult:
        """Purge a single surface from ``backends``, isolating failures so
        one bad pattern (e.g. Redis transient error) does not abort an
        entire purge run. ``unreachable`` holds the answer of a backend that
        took no connection: it stands for its later requests too."""

        result = SurfaceResult(code=surface.code)

        def ask(backend: Backend, request: Callable[[], Any]) -> Any:
            answer = unreachable.get(backend) or request()
            name = f"{surface.code}:{backend}"
            if answer.failure is PurgeFailure.NO_CONNECTION:
                unreachable[backend] = answer
                result.owed.add(name)
            elif answer.failure is PurgeFailure.MAY_PASS:
                result.owed.add(name)
            elif answer.failure is PurgeFailure.REFUSED:
                result.refused.add(name)
            return answer

        def ask_storefront(patterns: list[str], **options) -> bool:
            answer = ask(
                Backend.NUXT,
                lambda: nuxt_client.request_purge(patterns, **options),
            )
            result.nuxt_matched += answer.matched
            result.nuxt_deleted += answer.deleted
            result.nuxt_blocked += answer.blocked
            if answer.error:
                result.nuxt_error = answer.error
            return not answer.error

        in_django = Backend.DJANGO in backends
        for pattern in surface.django_patterns if in_django else ():
            try:
                matched = cache_instance.keys(pattern)
                safe, blocked = filter_protected(matched)
                result.django_matched += len(matched)
                result.django_blocked += len(blocked)
                if safe and not dry_run:
                    deleted = cache_instance.delete_raw_keys(safe)
                    # ``delete_raw_keys`` is typed as int | Awaitable
                    # depending on the Redis client; sync mode always
                    # returns int but the type stubs don't narrow.
                    if isinstance(deleted, int):
                        result.django_deleted += deleted
            except Exception as exc:
                logger.warning(
                    "Django purge failed for surface=%s pattern=%s: %s",
                    surface.code,
                    pattern,
                    exc,
                )
                result.django_error = str(exc)
                if isinstance(exc, TRANSIENT_NETWORK_ERRORS):
                    result.owed.add(surface.code)
                else:
                    result.refused.add(f"{surface.code}:{Backend.DJANGO}")

        if Backend.NUXT in backends:
            if surface.nuxt_patterns:
                ask_storefront(
                    list(surface.nuxt_patterns),
                    dry_run=dry_run,
                    tenant_config=surface.invalidates_tenant_config,
                )
            if not dry_run:
                CacheService._purge_queued(
                    surface.pages,
                    lambda paths: ask_storefront(list(nuxt_routes(*paths))),
                )
                CacheService._purge_queued(
                    surface.builder_documents,
                    lambda documents: ask_storefront(
                        [], builder_documents=documents
                    ),
                )

        if (
            surface.invalidates_gateway_feeds
            and Backend.GATEWAY in backends
            and not dry_run
        ):
            # No dry-run equivalent: the gateway endpoint deletes or it
            # does not, and reporting a speculative count would be worse
            # than reporting nothing.
            gateway_result = ask(
                Backend.GATEWAY, lambda: gateway_client.invalidate_feeds()
            )
            result.gateway_removed += gateway_result.removed
            if gateway_result.error:
                result.gateway_error = gateway_result.error

        return result

    @staticmethod
    def _purge_queued(
        queue: PurgeQueue | None, purge: Callable[[list[str]], bool]
    ) -> None:
        """Purge what waits in ``queue``, a request a batch. A batch the
        storefront did not purge stays claimed, for the next purge."""
        if queue is None:
            return
        for batch in queue.claim():
            if purge(batch):
                queue.settle(batch)

    @staticmethod
    def purge_all(
        *,
        dry_run: bool = False,
        actor: AbstractBaseUser | None = None,
    ) -> PurgeReport:
        codes = [s.code for s in iter_surfaces() if not s.danger]
        return CacheService.purge(
            codes,
            dry_run=dry_run,
            actor=actor,
            include_related=False,
        )

    @staticmethod
    def _log_audit(
        report: PurgeReport, *, actor: AbstractBaseUser | None
    ) -> None:
        resolved_actor = actor if actor and actor.is_authenticated else None
        try:
            CachePurgeLog.objects.create(
                actor=resolved_actor,
                # Captured now, while the identity and the schema are both
                # unambiguous. Reading either back later is what produced
                # cross-tenant rows attributed to the wrong person.
                actor_email=getattr(resolved_actor, "email", "") or "",
                schema_name=getattr(connection, "schema_name", "") or "",
                surfaces=[s.code for s in report.surfaces],
                dry_run=report.dry_run,
                # The operator-facing figures: what a real run removed,
                # or what a dry run would have. ``dry_run`` sits beside
                # them, so which one this is, is never ambiguous — and
                # a dry-run row of all zeroes told nobody anything.
                total_django=report.django_headline,
                total_nuxt=report.nuxt_headline,
                total_blocked=report.total_blocked,
                detail=[
                    {
                        "code": s.code,
                        "django_matched": s.django_matched,
                        "django_deleted": s.django_deleted,
                        "django_blocked": s.django_blocked,
                        "django_error": s.django_error,
                        "nuxt_matched": s.nuxt_matched,
                        "nuxt_deleted": s.nuxt_deleted,
                        "nuxt_blocked": s.nuxt_blocked,
                        "nuxt_error": s.nuxt_error,
                        "gateway_error": s.gateway_error,
                    }
                    for s in report.surfaces
                ],
            )
        except Exception as exc:  # pragma: no cover — audit failure
            logger.warning("Failed to write CachePurgeLog: %s", exc)
