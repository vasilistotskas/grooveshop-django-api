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
missing or differs, one ``transaction.on_commit`` callback hands the purge on
with ``core.cache.invalidation.queue_model_purge(ContentPage)`` (recording
``ContentPage``'s surfaces and queueing
``core.tasks.invalidate_cache_surfaces_task`` via ``dispatch_on_commit``) and
only then records the new map: outside a transaction it runs at once, inside
one on commit, and not at all on rollback.

The hand-off raises on failure, unlike a save's (``_queue`` logs). When Redis
refuses it, no record is written and the command ends with a
``CommandError`` (exit 1), as an unreadable database does, so the next run
purges again.

If the broker is unreachable during the hand-off, ``dispatch_on_commit``
keeps a ``tenant.DeferredDispatch`` row for ``redispatch_deferred_tasks``
to publish later. If ``CacheService.purge`` fails later when the task runs,
``run_queued_purge`` logs a warning while the new map is already recorded,
so stale copies expire on their TTL or wait for an operator purge.
"""

from __future__ import annotations

from functools import partial

from django.core import cache as django_cache
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django_tenants import utils as tenant_utils

from core.cache import invalidation as cache_invalidation
from core.management.tenant_mixin import TenantCommandMixin
from page_config.models import ContentPage, served_content_page_versions

VERSIONS_CACHE_KEY = "page_config:served_content_page_versions"


def _purge_and_record(schema_name: str, versions: dict[str, str]) -> None:
    """Hand the purge on, then record *versions*, in *schema_name*.

    The record is written only once the hand-off has been made, so a failed
    one leaves the old record and the next run purges again.
    """
    with tenant_utils.schema_context(schema_name):
        try:
            cache_invalidation.queue_model_purge(ContentPage, schema_name)
        except Exception as exc:
            raise CommandError(
                f"{schema_name}: the purge of the cached content pages "
                f"could not be handed off ({type(exc).__name__}: {exc}). "
                "No record was written: run the command again once Redis "
                "answers."
            ) from exc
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
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                self._purge_if_changed(
                    connections[DEFAULT_DB_ALIAS].schema_name
                )

    def _purge_if_changed(self, schema_name: str) -> None:
        with transaction.atomic():
            current = served_content_page_versions()
        previous = django_cache.cache.get(VERSIONS_CACHE_KEY)
        if previous == current:
            self.stdout.write(f"{schema_name}: unchanged")
            return

        transaction.on_commit(partial(_purge_and_record, schema_name, current))

        if previous is None:
            self.stdout.write(f"{schema_name}: purged (no record)")
        else:
            changed = _changed_page_count(previous, current)
            self.stdout.write(
                f"{schema_name}: purged ({changed} pages changed)"
            )
