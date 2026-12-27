"""Record what everybody was offered before ``ProductOfferSpell`` existed.

A step of ``manage.py prepare_release``, so the record is there before the
release that reads it serves. What it proves and what it leaves out:
``product.pricing.offer_evidence``. ``--dry-run`` writes nothing and prints
the same report. It can run again: ``product.pricing.offer_backfill``.
"""

from __future__ import annotations

from datetime import UTC, datetime

from django import db
from django.core.management.base import BaseCommand, CommandError

from core.management.tenant_mixin import TenantCommandMixin
from product.pricing.offer_backfill import (
    OfferBackfill,
    backfill_offers,
    queue_price_run,
)


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Record the prices below the page's that every shopper was offered "
        "in the last 30 days, with an amount off or a published code, as far "
        "as the store's rows prove them."
    )

    require_tenant_scope = True
    include_suspended_stores = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be recorded and write nothing.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        failed = []
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                try:
                    self._report(backfill_offers(dry_run=dry_run), dry_run)
                    if not dry_run:
                        queue_price_run()
                except Exception as error:
                    # The stores after it still get theirs.
                    failed.append(f"{db.connection.schema_name}: {error!r}")
        if failed:
            raise CommandError("Not recorded for " + "; ".join(failed))

    def _report(self, found: OfferBackfill, dry_run: bool) -> None:
        evidence = found.evidence
        self.stdout.write(
            "promotions: nothing says since when they are on"
            if evidence.switched_on is None
            else f"promotions: on since {_utc(evidence.switched_on)} UTC"
        )
        for offer in evidence.known:
            before = (
                "; what it offered before is not recorded"
                if offer.unknown_before
                else ""
            )
            self.stdout.write(
                f"promotion {offer.promotion.pk}: {_utc(offer.since)} to "
                f"{_utc(offer.until)} UTC{before}"
            )
        for pk, why in sorted(evidence.undated.items()):
            self.stdout.write(f"promotion {pk}: not recorded, {why}")
        verb = "to record" if dry_run else "recorded"
        self.stdout.write(
            f"{found.periods} periods {verb} for {found.products} products; "
            f"{found.unproven} left out, not proven"
        )


def _utc(moment: datetime) -> str:
    return f"{moment.astimezone(UTC):%Y-%m-%d %H:%M}"
