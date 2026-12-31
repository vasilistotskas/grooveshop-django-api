from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

# The default backend is core.cache_backend.CustomCache (see CACHES) —
# the proxy delegates its raw-key helpers (keys/delete_raw_keys/
# clear_by_prefixes) to it.
from django.core.cache import cache as cache_instance
from django.db import connection
lazy from django.contrib.auth.models import AbstractBaseUser

from core.cache import edge as edge_cache
from core.cache import gateway as gateway_client
from core.cache import nuxt as nuxt_client
from core.cache.backends import (
    MAY_PASS,
    NOT_ASKED,
    Backend,
    PurgeFailure,
)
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
    failures: dict[Backend, PurgeFailure] = field(default_factory=dict)

    def note_failure(self, backend: Backend, failure: PurgeFailure) -> None:
        """One of the surface's requests failed; one that may pass counts
        over the others, since the backend is asked again for all."""
        if self.failures.get(backend) not in MAY_PASS:
            self.failures[backend] = failure

    @property
    def owed(self) -> list[str]:
        """What a later purge still has to do, as ``CacheService.purge``
        takes it: the backends that failed. The whole surface when Django's
        cache did, because the other two fill theirs from it."""
        backends = [b for b, f in self.failures.items() if f in MAY_PASS]
        if Backend.DJANGO in backends:
            return [self.code]
        return [f"{self.code}:{backend}" for backend in backends]

    @property
    def refused(self) -> list[str]:
        """What no later purge can do."""
        return [
            f"{self.code}:{backend}"
            for backend, failure in self.failures.items()
            if failure is PurgeFailure.REFUSED
        ]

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


def _targets(
    codes: Iterable[str], *, include_related: bool
) -> dict[str, set[Backend]]:
    """The surfaces ``codes`` name, each with the backends to purge.

    A code names every backend, and the related surfaces with it;
    ``products:gateway`` that one backend of that one surface.
    """
    whole: list[str] = []
    single: list[tuple[str, Backend]] = []
    for name in codes:
        code, _, backend = name.partition(":")
        if backend in Backend:
            single.append((code, Backend(backend)))
        else:
            whole.append(name)
    if include_related:
        whole = expand_with_related(whole)
    targets = {code: set(Backend) for code in whole}
    for code, backend in single:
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
        """Purge the surfaces ``codes`` name (:func:`_targets`).

        A backend that gave no answer is not asked again: what is left for
        it fails untried, so a purge waits out one time-out a backend.
        """
        report = PurgeReport(dry_run=dry_run)
        targets = _targets(codes, include_related=include_related)
        silent: set[Backend] = set()

        purged_pages = False
        for code in _documents_last(targets):
            try:
                surface = get_surface(code)
            except KeyError:
                logger.warning("Skipping unknown cache surface: %s", code)
                continue

            result = CacheService._purge_surface(
                surface,
                dry_run=dry_run,
                backends=targets[code],
                silent=silent,
            )
            report.surfaces.append(result)
            # Pages Nitro still holds are not refetched from it: the purge
            # that drops them comes back here.
            if (
                Backend.NUXT in targets[code]
                and result.failures.get(Backend.NUXT) not in MAY_PASS
            ):
                purged_pages = purged_pages or any(
                    pattern.startswith(NUXT_ROUTE_PREFIX)
                    for pattern in surface.nuxt_patterns
                )

        # The rendered pages Nitro just dropped are also cached at the
        # Cloudflare edge, which refetches them from Nitro once purged.
        if purged_pages and not dry_run:
            edge_cache.schedule_purge()

        CacheService._log_audit(report, actor=actor)
        return report

    @staticmethod
    def _purge_surface(
        surface: CacheSurface,
        *,
        dry_run: bool,
        backends: set[Backend],
        silent: set[Backend],
    ) -> SurfaceResult:
        """Purge a single surface from ``backends``, isolating failures so
        one bad pattern (e.g. Redis transient error) does not abort an
        entire purge run. A backend that gives no answer joins ``silent``."""

        result = SurfaceResult(code=surface.code)

        def fail(backend: Backend, failure: PurgeFailure) -> None:
            result.note_failure(backend, failure)
            if failure is PurgeFailure.NO_ANSWER:
                silent.add(backend)

        def ask_storefront(patterns: list[str], **request) -> bool:
            if Backend.NUXT in silent:
                result.nuxt_error = result.nuxt_error or NOT_ASKED
                fail(Backend.NUXT, PurgeFailure.NO_ANSWER)
                return False
            answer = nuxt_client.request_purge(patterns, **request)
            result.nuxt_matched += answer.matched
            result.nuxt_deleted += answer.deleted
            result.nuxt_blocked += answer.blocked
            if answer.error:
                result.nuxt_error = answer.error
                fail(Backend.NUXT, answer.failure)
            return not answer.error

        for pattern in (
            surface.django_patterns if Backend.DJANGO in backends else ()
        ):
            if Backend.DJANGO in silent:
                result.django_error = result.django_error or NOT_ASKED
                fail(Backend.DJANGO, PurgeFailure.NO_ANSWER)
                break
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
                fail(
                    Backend.DJANGO,
                    PurgeFailure.NO_ANSWER
                    if isinstance(exc, TRANSIENT_NETWORK_ERRORS)
                    else PurgeFailure.REFUSED,
                )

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

        # No dry-run equivalent: the gateway endpoint deletes or it does
        # not, and reporting a speculative count would be worse than
        # reporting nothing.
        if (
            surface.invalidates_gateway_feeds
            and Backend.GATEWAY in backends
            and not dry_run
        ):
            if Backend.GATEWAY in silent:
                result.gateway_error = NOT_ASKED
                fail(Backend.GATEWAY, PurgeFailure.NO_ANSWER)
                return result
            feeds = gateway_client.invalidate_feeds()
            result.gateway_removed += feeds.removed
            if feeds.error:
                result.gateway_error = feeds.error
                fail(Backend.GATEWAY, feeds.failure)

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
                    }
                    for s in report.surfaces
                ],
            )
        except Exception as exc:  # pragma: no cover — audit failure
            logger.warning("Failed to write CachePurgeLog: %s", exc)
