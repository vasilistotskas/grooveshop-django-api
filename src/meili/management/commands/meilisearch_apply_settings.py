"""
Management command to apply index settings updates without reindexing.

This command discovers every concrete model inheriting from ``IndexMixin`` and
updates its Meilisearch index settings based on its ``MeiliMeta``
configuration.

CROSS-REPO CONSUMER - do not delete: the grooveshop-infrastructure
prepare-helm PreSync job runs this on EVERY deploy
(manifests/app-constructs/grooveshop/prepare-helm/templates/job.yaml)
so MeiliMeta settings changes (sortable/filterable/ranking fields) never
drift from the live indexes. A drifted sortable field once made every
``?sort=`` product query 500.
"""

from __future__ import annotations

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.utils.translation import gettext as _

from core.management.tenant_mixin import TenantCommandMixin
from meili.models import IndexMixin


def _discover_indexable_models() -> list[type[IndexMixin]]:
    models = [
        model for model in apps.get_models() if IndexMixin in model.__mro__
    ]
    return sorted(models, key=lambda model: model._meta.label)


class Command(TenantCommandMixin, BaseCommand):
    help = _("Apply index settings updates to Meilisearch without reindexing")

    def add_arguments(self, parser):
        parser.add_argument(
            "--index",
            type=str,
            help=_(
                "Specific index model name to update (e.g. ProductTranslation)"
            ),
            required=False,
        )
        self.add_tenant_arguments(parser)

    def handle(self, *args, **options):
        self._failures: list[str] = []
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                self._handle_for_schema(*args, **options)

        # Raised after EVERY schema has been attempted, never inside the
        # loop. This is the PreSync hook on every deploy: aborting on the
        # first failing tenant would leave every store after it on the
        # settings drift the command exists to prevent, the drift that
        # "once made every ?sort= product query 500". Exiting non-zero is
        # still non-negotiable; announcing success after catching a
        # failure is what this replaced.
        if self._failures:
            raise CommandError(
                "Index settings NOT applied: " + "; ".join(self._failures)
            )

        self.stdout.write(
            self.style.SUCCESS("\nAll index settings updated successfully!")
        )

    def _handle_for_schema(self, *args, **options):
        models = _discover_indexable_models()
        by_name = {model.__name__: model for model in models}
        index_name = options.get("index")

        if index_name:
            model = by_name.get(index_name)
            if model is None:
                # A CommandError, not an error line and exit 0: a typo in
                # --index otherwise reported "unknown" and then still
                # succeeded, having applied nothing.
                valid = ", ".join(by_name)
                raise CommandError(
                    f"Unknown index: {index_name}. Valid options: {valid}"
                )
            self._update_index(model)
        else:
            for model in models:
                self._update_index(model)

    def _record_failure(self, index_name: str, exc: Exception) -> None:
        """Record a failure against the schema it happened in.

        The run continues to the remaining tenants, so an entry naming
        only the index would not say WHICH store is still drifted.
        ``connection.schema_name`` is read here rather than threaded
        through because every caller runs inside ``tenant_context``.
        """
        self._failures.append(f"{connection.schema_name}/{index_name}: {exc!s}")

    def _describe(self, model) -> None:
        """Print what was applied, read from the model, never retyped."""
        applied = model.get_meili_settings()
        self.stdout.write(
            "  - filterable: "
            + ", ".join(applied.filterable_fields or [])
            + f" (range: {', '.join(applied.range_fields or []) or 'none'})"
        )
        self.stdout.write(
            "  - sortable: " + ", ".join(applied.sortable_fields or [])
        )
        self.stdout.write(f"  - facetSearch: {applied.facet_search}")
        self.stdout.write(f"  - faceting: {applied.faceting}")
        self.stdout.write(f"  - pagination: {applied.pagination}")

    def _update_index(self, model: type[IndexMixin]) -> None:
        """Update one IndexMixin model's index settings."""
        name = model.__name__
        self.stdout.write(f"\nUpdating {name} index settings...")

        try:
            model.update_meili_settings()
            self.stdout.write(
                self.style.SUCCESS(f"✓ {name} settings updated successfully")
            )
            self._describe(model)
        except Exception as e:
            self.stdout.write(
                self.style.ERROR(f"✗ Failed to update {name} settings: {e!s}")
            )
            self._record_failure(name, e)
