"""Purge cached content pages for stores whose served texts changed.

    uv run python manage.py purge_changed_content_pages --all-tenants
    uv run python manage.py purge_changed_content_pages --tenant webside

A content page's served text (``page_config.models.served_text``) fills its
generated blocks from code tables (``page_config.legal_disclosures``), so a
Django release can change what a page serves and its ``content_hash``
without any store write firing a purge. Until the storefront's cached
content-page response expires (up to about an hour), checkouts send the old
``contentHashes`` and hit 409 ``legal_document_changed``.

An operator runs this command after a deploy. For each store it computes
``served_content_page_versions()`` and compares it with the map stored in
that store's cache (``VERSIONS_CACHE_KEY``, no expiry). When the record is
missing or differs, the command purges ``ContentPage``'s surfaces in-process
through ``CacheService.purge`` and records the new map only once the purge
returns with no failed surface. Redis evicts its least-recently-used keys,
so losing a record safely triggers one more purge for that store.

The command checks every selected store, reports each failure to stderr
and raises one ``CommandError`` (exit 1) at the end if any store failed.
If the pages or record cannot be read, a surface fails, the purge raises
or the record cannot be written, the next run checks that store again. When
``DISABLE_CACHE`` is set, there is nothing cached to purge and the command
prints a skipped line per store without purging or writing a record.

The Cloudflare edge purge is the one part left to a later step:
``CacheService.purge`` queues ``core.tasks.purge_edge_cache_task`` via
``core.cache.edge.schedule_purge`` after Nitro's pages are dropped.
"""

from __future__ import annotations

from django.conf import settings
from django.core import cache as django_cache
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections

from core.cache.invalidation import surfaces_invalidated_by
from core.cache.service import CacheService
from core.cache_backend import REDIS_UNAVAILABLE, STRICT_NAMESPACE
from core.management.tenant_mixin import TenantCommandMixin
from page_config.models import ContentPage, served_content_page_versions

VERSIONS_CACHE_KEY = (
    f"{STRICT_NAMESPACE}page_config:served_content_page_versions"
)


def _changed_page_count(
    previous: dict[str, str], current: dict[str, str]
) -> int:
    return len(
        {
            key.partition(":")[0]
            for key in previous.keys() | current.keys()
            if previous.get(key) != current.get(key)
        }
    )


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Purge cached content pages for stores whose served texts changed "
        "since the last recorded run."
    )
    require_tenant_scope = True
    # A purge asks the storefront and the edge to drop a store's copies, a
    # service called for the store; a suspended store serves none.
    include_suspended_stores = False

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)

    def handle(self, *args, **options):
        failures = []
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                schema_name = connections[DEFAULT_DB_ALIAS].schema_name
                try:
                    self._purge_if_changed(schema_name)
                except CommandError as exc:
                    self.stderr.write(str(exc))
                    failures.append(schema_name)

        if failures:
            raise CommandError(
                f"Content pages not purged in {len(failures)} store(s): "
                f"{', '.join(failures)}. No record was written for them, "
                "so the next run purges them again."
            )

    def _purge_if_changed(self, schema_name: str) -> None:
        if settings.DISABLE_CACHE:
            self.stdout.write(f"{schema_name}: skipped (caching disabled)")
            return

        try:
            current = served_content_page_versions()
        except DatabaseError as exc:
            raise CommandError(
                f"{schema_name}: the served content pages could not be read "
                f"({type(exc).__name__}: {exc}). No record was written."
            ) from exc

        try:
            previous = django_cache.cache.get(VERSIONS_CACHE_KEY)
        except REDIS_UNAVAILABLE as exc:
            raise CommandError(
                f"{schema_name}: the record of served versions could not "
                f"be read ({type(exc).__name__}: {exc})."
            ) from exc
        if previous == current:
            self.stdout.write(f"{schema_name}: unchanged")
            return

        try:
            report = CacheService.purge(
                sorted(surfaces_invalidated_by(ContentPage))
            )
        except Exception as exc:
            raise CommandError(
                f"{schema_name}: the purge of the cached content pages "
                f"failed ({type(exc).__name__}: {exc}). "
                "No record was written, so the next run purges "
                "this store again."
            ) from exc

        if report.failed_surfaces:
            failed = ", ".join(s.code for s in report.failed_surfaces)
            raise CommandError(
                f"{schema_name}: the purge of the cached content pages "
                f"failed for surfaces: {failed}. "
                "No record was written, so the next run purges "
                "this store again."
            )

        try:
            django_cache.cache.set(VERSIONS_CACHE_KEY, current, timeout=None)
        except REDIS_UNAVAILABLE as exc:
            raise CommandError(
                f"{schema_name}: purged, but the record of served versions "
                f"could not be written ({type(exc).__name__}: {exc}). "
                "The next run purges this store again."
            ) from exc

        if previous is None:
            self.stdout.write(f"{schema_name}: purged (no record)")
        else:
            changed = _changed_page_count(previous, current)
            self.stdout.write(
                f"{schema_name}: purged (pages changed: {changed})"
            )
