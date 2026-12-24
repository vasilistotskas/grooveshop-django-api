"""Stamp the orders that closed unpaid, and reopen the payments of open ones.

Run it after the release that added ``Order.closed_unpaid_at``, when the last
pod of the previous one has exited: that release keeps closing orders without
the stamp, and marking unpaid ones refunded, on the migrated schema
(``order.closed_unpaid_backfill`` says how an order is read). Idempotent.
``--dry-run`` writes nothing and lists what it would.
"""

from __future__ import annotations

from django.apps import apps
from django.core.management.base import BaseCommand

from core.management.tenant_mixin import TenantCommandMixin
from order.closed_unpaid_backfill import (
    backfill_closed_unpaid,
    find_closed_unpaid,
)


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Write when each order closed unpaid, for the orders that closed "
        "before the platform stored it, and put the payment of an open "
        "order back to PENDING when it was marked refunded although its "
        "money was never collected."
    )

    require_tenant_scope = True
    include_suspended_stores = True

    def add_arguments(self, parser):
        self.add_tenant_arguments(parser)
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List the orders and write nothing.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        run = find_closed_unpaid if dry_run else backfill_closed_unpaid
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                found = run(apps)
                self.stdout.write(
                    f"{'Would stamp' if dry_run else 'Stamped'} "
                    f"{len(found.closed)} orders; "
                    f"{len(found.miscounted)} were counted as sales again: "
                    f"{found.miscounted}; "
                    f"{len(found.reopened)} payments back to pending: "
                    f"{found.reopened}, of them delivered, check the "
                    f"courier's payout: {found.delivered}; "
                    f"{len(found.unclear)} unclear, left as they are: "
                    f"{found.unclear}"
                )
