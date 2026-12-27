"""Book the cash couriers collected that is missing from the orders' ledger.

A collection is booked once, when its courier proves it: ACS's payout, BOX
NOW's delivery. Until #1481 two of them were dropped: one that came after the
order had closed unpaid, and BOX NOW's for an order that staff had marked as
delivered before. No poll and no payout run comes back to either.

Each is booked as it would be now (``shipping.parcel_reports.
record_collected_cash``), and its line says what that means for its order: the
cash pays it, is owed back, or is a second payment. Staff get the note and the
alert of the last two. An order that was paid with no collection on its ledger
is left alone, and so is a deleted one, which is named.

The customer gets no email or notification about the order. One whose order is
completed by it gets the points of any completed order, and is told when they
reach a new loyalty tier.

A command and not a task: it repairs what is past, and somebody should read
the list first. A dry run unless ``--apply``; run again, it finds nothing.
"""

from typing import Any

from django import db
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.management.tenant_mixin import TenantCommandMixin
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from shipping.interfaces import (
    ShippingCarrierInterface,
    registered_providers,
)
from shipping.locks import lock_with_order
from shipping.parcel_reports import record_collected_cash

#: What the cash means for its order, as a line says it.
OUTCOMES: dict[CashSettlement, str] = {
    CashSettlement.PAID: "pays the order",
    CashSettlement.AFTER_CLOSE: "owed back, the order had closed unpaid",
    CashSettlement.SECOND: "a second payment, another collection paid it",
    # Listed, and booked by its courier's own run before this one got to it.
    CashSettlement.KNOWN: "booked meanwhile, nothing to do",
}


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
        self._failures: list[str] = []
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                self._handle_for_schema(apply_changes=options["apply"])
        # After every store: one order that cannot be booked keeps no other
        # from it.
        if self._failures:
            raise CommandError("NOT booked: " + "; ".join(self._failures))

    def _handle_for_schema(self, *, apply_changes: bool) -> None:
        found = 0
        for carrier in registered_providers():
            unbooked = carrier.unbooked_collections()
            if unbooked is None:
                continue
            for shipment in unbooked.select_related("order").order_by(
                "order_id"
            ):
                order = shipment.order
                cash = carrier.collected_cash(shipment)
                line = (
                    f"  order {order.pk}: {order.status}, payment "
                    f"{order.payment_status}, parcel {cash.reference} "
                    f"({carrier.code}), {cash.amount.amount} "
                    f"{cash.amount.currency}: "
                )
                if order.is_deleted:
                    self.stdout.write(f"{line}left alone, the order is deleted")
                    continue
                if apply_changes:
                    try:
                        settlement = self._book(carrier, shipment)
                    except Exception as exc:
                        self.stderr.write(
                            self.style.ERROR(f"{line}failed: {exc}")
                        )
                        self._failures.append(
                            f"{db.connection.schema_name}/order {order.pk}: "
                            f"{exc}"
                        )
                        continue
                else:
                    settlement = OfflineSettlementService.cash_settlement(
                        order,
                        amount=cash.amount,
                        provider=cash.provider,
                        reference=cash.reference,
                    )
                found += settlement is not CashSettlement.KNOWN
                self.stdout.write(line + OUTCOMES[settlement])
        self.stdout.write(
            f"{db.connection.schema_name}: {found} collection(s) "
            + ("booked." if apply_changes else "to book (dry run).")
        )

    @staticmethod
    @transaction.atomic
    def _book(
        carrier: ShippingCarrierInterface, shipment: Any
    ) -> CashSettlement:
        locked = lock_with_order(
            type(shipment)._default_manager.filter(pk=shipment.pk)
        )
        return record_collected_cash(
            locked, carrier.collected_cash(locked), silent_for_customer=True
        )
