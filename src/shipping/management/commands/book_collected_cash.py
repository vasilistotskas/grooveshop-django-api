"""Book the cash couriers collected that is missing from the orders' ledger.

A collection is booked once, when its courier proves it: ACS's payout, BOX
NOW's delivery. Until #1481 two of them were dropped: one that came after the
order had closed unpaid, and BOX NOW's for an order that staff had marked as
delivered before. No poll and no payout run comes back to either.

Each is booked as it would be now (``shipping.parcel_reports.
record_collected_cash``): an order that waits for the money is paid, and one
that closed owes it back, with the note and the alert to staff. The customers
are not written to. An order that was paid with no collection on its ledger is
from before the ledger and is left alone.

A command and not a task: it repairs what is past, and somebody should read
the list first. A dry run unless ``--apply``; run again, it finds nothing.
"""

from django import db
from django.core.management.base import BaseCommand
from django.db import transaction

from core.management.tenant_mixin import TenantCommandMixin
from shipping.interfaces import registered_providers
from shipping.locks import lock_with_order


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Book the cash couriers collected that is missing from the orders' "
        "ledger (dry run unless --apply)."
    )

    # Orders and shipments are tenant-schema tables. A suspended store is left
    # out: staff are written to.
    require_tenant_scope = True

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Book them. Without it the command only lists them.",
        )
        self.add_tenant_arguments(parser)

    def handle(self, *args, **options):
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                self._handle_for_schema(apply_changes=options["apply"])

    def _handle_for_schema(self, *, apply_changes: bool) -> None:
        found = 0
        for carrier in registered_providers():
            unbooked = carrier.unbooked_collections()
            if unbooked is None:
                continue
            for shipment in unbooked.select_related("order").order_by("order"):
                found += 1
                order = shipment.order
                self.stdout.write(
                    f"  order {order.pk}: {order.status}, payment "
                    f"{order.payment_status}, parcel "
                    f"{carrier.shipment_number(shipment)} ({carrier.code})"
                )
                if apply_changes:
                    with transaction.atomic():
                        carrier.book_collection(
                            lock_with_order(
                                type(shipment)._default_manager.filter(
                                    pk=shipment.pk
                                )
                            )
                        )
        self.stdout.write(
            f"{db.connection.schema_name}: {found} collection(s) "
            + ("booked." if apply_changes else "to book (dry run).")
        )
