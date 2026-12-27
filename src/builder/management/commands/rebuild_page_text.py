"""Rebuild ``BuilderPageText`` rows from each store's current release.

    uv run python manage.py rebuild_page_text --tenant webside
    uv run python manage.py rebuild_page_text --all-tenants

``--stale`` leaves out a store whose texts were read with the block list this
image pins. ``after_release`` runs it so on every deploy. Leave it out after a
change to what is read of a block (``page_text.extract``,
``BUILDER_PAGE_TEXT_MAX_CHARS``): the block list says nothing of that.

A store that fails does not stop the others; the command then fails and names
it.
"""

from __future__ import annotations

from django import db
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django_tenants import utils as tenant_utils

from builder import page_text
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
        parser.add_argument(
            "--stale",
            action="store_true",
            help=(
                "Only stores whose texts were read with another block list "
                "than the pinned one"
            ),
        )

    def handle(self, *args, **options):
        failures: list[str] = []
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                schema_name = db.connection.schema_name
                try:
                    rebuilt = page_text.rebuild_current(
                        only_stale=options["stale"]
                    )
                except DatabaseError as exc:
                    if not tenant_utils.schema_exists(
                        schema_name, db.connection.alias
                    ):
                        self.stdout.write(f"{schema_name}: gone, skipped")
                        continue
                    self._record_failure(failures, schema_name, exc)
                except Exception as exc:
                    self._record_failure(failures, schema_name, exc)
                else:
                    status = "rebuilt" if rebuilt else "nothing to do"
                    self.stdout.write(f"{schema_name}: {status}")

        if failures:
            raise CommandError("Page text NOT rebuilt: " + "; ".join(failures))

    def _record_failure(
        self, failures: list[str], schema_name: str, exc: Exception
    ) -> None:
        self.stderr.write(
            self.style.ERROR(
                f"{schema_name}: failed to rebuild page text: {exc}"
            )
        )
        failures.append(f"{schema_name}: {exc}")
