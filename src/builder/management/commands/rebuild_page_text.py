"""Rebuild ``BuilderPageText`` rows from each store's current release.

    uv run python manage.py rebuild_page_text --tenant webside
    uv run python manage.py rebuild_page_text --all-tenants

Run once after deploying ``BuilderPageText`` so existing stores populate their
page text rows before the Meilisearch index is synced.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from builder import page_text
from builder.services.publishing import lock_release_sequence
from builder.services.releases import published_versions
from core.management.tenant_mixin import TenantCommandMixin


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Rebuild BuilderPageText rows for each store from its current release."
    )
    require_tenant_scope = True
    # The rows are the store's own data, and activating a suspended store
    # re-syncs its indexes from them (tenant.lifecycle.activate_tenant).
    include_suspended_stores = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)

    def handle(self, *args, **options):
        for ctx in self.iter_tenant_contexts(options):
            with ctx, transaction.atomic():
                lock_release_sequence()
                page_text.rebuild(published_versions())
