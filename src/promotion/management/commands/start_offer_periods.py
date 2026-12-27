"""Begin ``OfferPeriod`` with the promotions that run as the table arrives.

A step of ``manage.py prepare_release``, so the rows are there before the
release that keeps them serves. Since when each promotion is offered as it
is, and what proves it: ``promotion.first_offer_periods``. It prints each one,
so the deploy's log names those that begin with the release. Once a release
that keeps the rows has served it leaves them alone.
"""

from __future__ import annotations

from datetime import UTC

from django import db
from django.core.management.base import BaseCommand, CommandError

from core.management.tenant_mixin import TenantCommandMixin
from promotion.first_offer_periods import (
    FirstPeriods,
    queue_price_run,
    rows_are_kept,
    start_offer_periods,
)


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Record since when each promotion that runs offers what it does, as "
        "far as the store's rows prove it, before the release that keeps "
        "that record serves."
    )

    require_tenant_scope = True
    include_suspended_stores = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)

    def handle(self, *args, **options):
        if rows_are_kept():
            self.stdout.write(
                "A release that keeps what promotions offered has served: "
                "nothing to start."
            )
            return
        failed = []
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                try:
                    self._report(start_offer_periods())
                    queue_price_run()
                except Exception as error:
                    # The stores after it still get theirs.
                    failed.append(f"{db.connection.schema_name}: {error!r}")
        if failed:
            raise CommandError("Not started for " + "; ".join(failed))

    def _report(self, found: FirstPeriods) -> None:
        for pk, since in found.since.items():
            self.stdout.write(
                f"promotion {pk}: since "
                f"{since.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
            )
        for pk, why in found.undated.items():
            self.stdout.write(
                f"promotion {pk}: since this release, not dated: {why}"
            )
        self.stdout.write(
            f"{len(found.since)} promotions dated, {len(found.undated)} not"
        )
