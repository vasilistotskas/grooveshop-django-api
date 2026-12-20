"""Purge cached content pages for stores whose served texts changed.

A content page's served text (``page_config.models.served_text``) fills its
generated blocks from code tables (``page_config.legal_disclosures``), so a
Django release can change what a page serves and its ``content_hash``
without any store write firing a purge. Until the storefront's cached
content-page response expires (up to about an hour), checkouts send the old
``contentHashes`` and hit 409 ``legal_document_changed``.

The post-deploy hook runs this command once the release serves. For each
store schema it computes ``served_content_page_versions()`` and compares it
with the map stored in that store's default cache (``VERSIONS_CACHE_KEY``,
no expiry). When the record is missing or differs, it calls
``core.cache.invalidation.mark_model_stale(ContentPage)`` and records the
new map via ``transaction.on_commit`` after that call: outside a
transaction, ``mark_model_stale`` flushes synchronously (recording
``ContentPage``'s surfaces in Redis and queueing
``core.tasks.invalidate_cache_surfaces_task`` via ``dispatch_on_commit``)
before the new version map is written; inside a transaction, both run on
commit in that order and neither runs on rollback.

If the broker is unreachable during hand-off, ``dispatch_on_commit`` keeps a
``tenant.DeferredDispatch`` row for ``redispatch_deferred_tasks`` to publish
later. If ``CacheService.purge`` fails later when the task runs,
``run_queued_purge`` logs a warning while the new version map is already
recorded, so stale copies expire on their TTL or wait for an operator purge
(a task killed before ``settle_claim`` leaves its claimed surfaces in flight
for redelivery).

Usage:
    manage.py purge_changed_content_pages
"""

from __future__ import annotations

from functools import partial

from django.core import cache as django_cache
from django.core.management.base import BaseCommand
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections, transaction
from django_tenants import utils as tenant_utils

from core.cache import invalidation as cache_invalidation
from page_config.models import ContentPage, served_content_page_versions
from tenant.models import Tenant

VERSIONS_CACHE_KEY = "page_config:served_content_page_versions"


def _write_record(schema_name: str, versions: dict[str, str]) -> None:
    with tenant_utils.schema_context(schema_name):
        django_cache.cache.set(VERSIONS_CACHE_KEY, versions, timeout=None)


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


class Command(BaseCommand):
    help = (
        "Purge cached content pages for stores whose served texts changed "
        "since the last recorded run."
    )

    def handle(self, *args, **options):
        connection = connections[DEFAULT_DB_ALIAS]
        schemas = (
            Tenant.objects.exclude(
                schema_name=tenant_utils.get_public_schema_name()
            )
            .order_by("schema_name")
            .values_list("schema_name", flat=True)
        )
        for schema_name in schemas:
            try:
                with (
                    tenant_utils.schema_context(schema_name),
                    transaction.atomic(using=connection.alias),
                ):
                    current = served_content_page_versions()
            except DatabaseError:
                if tenant_utils.schema_exists(schema_name, connection.alias):
                    raise
                self.stdout.write(f"{schema_name}: gone, skipped")
                continue

            with tenant_utils.schema_context(schema_name):
                previous = django_cache.cache.get(VERSIONS_CACHE_KEY)
                if previous == current:
                    self.stdout.write(f"{schema_name}: unchanged")
                    continue

                cache_invalidation.mark_model_stale(ContentPage)
                transaction.on_commit(
                    partial(_write_record, schema_name, current)
                )

            if previous is None:
                self.stdout.write(f"{schema_name}: purged (no record)")
            else:
                changed = _changed_page_count(previous, current)
                self.stdout.write(
                    f"{schema_name}: purged ({changed} pages changed)"
                )
