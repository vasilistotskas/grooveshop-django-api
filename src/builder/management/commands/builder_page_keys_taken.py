"""The stores' own pages whose address a new page type would take.

    uv run python manage.py builder_page_keys_taken product cart checkout --all-tenants
    uv run python manage.py builder_page_keys_taken product --tenant webside

A page type of the storefront (a key of its catalogue's ``templates``) takes
that word from the pages a store makes: ``/cart`` is then the cart, and the
store's own ``page:cart`` would be read in its place
(``published._page_document_key``). Run this with the new keys before the
storefront's catalogue names them. It lists every ``page:<key>`` a store
holds: a draft, a published page, and a deleted page whose versions are still
stored. It reads only, and exits 0 whether or not it finds one.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from builder.models import BuilderDocument, DocumentKind, kind_of_key
from builder.services.releases import published_versions
from core.management.tenant_mixin import TenantCommandMixin


class Command(TenantCommandMixin, BaseCommand):
    help = "List the pages of a store whose key a new page type would take."
    require_tenant_scope = True
    include_suspended_stores = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)
        parser.add_argument(
            "names",
            nargs="+",
            metavar="KEY",
            help="A key the storefront is about to use (product, cart, ...).",
        )

    def handle(self, *args, **options):
        keys = [f"{DocumentKind.PAGE.value}:{n}" for n in options["names"]]
        if wrong := [key for key in keys if kind_of_key(key) is None]:
            raise CommandError(f"Not a page key: {', '.join(wrong)}")
        for context in self.iter_tenant_contexts(options):
            with context:
                self._store(keys)

    def _store(self, keys: list[str]) -> None:
        released = published_versions()
        documents = (
            BuilderDocument.objects.all_with_deleted()
            .filter(key__in=keys)
            .order_by("key")
        )
        for document in documents:
            state = (
                "deleted"
                if document.is_deleted
                else "published"
                if document.key in released
                else "draft"
            )
            self.stdout.write(f"{document.key} ({state})")
        if not documents:
            self.stdout.write("none")
