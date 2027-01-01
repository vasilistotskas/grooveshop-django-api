"""Book the cash couriers collected that is missing from the orders' ledger.

A collection is booked once, when its courier proves it: ACS's payout, BOX
NOW's delivery. Until #1481 two of them were dropped: one that came after the
order had closed unpaid, and BOX NOW's for an order that staff had marked as
delivered before. No poll and no payout run comes back to either.

Each is booked as it would be now (``shipping.parcel_reports.
record_collected_cash``), and its line says what that means for its order: the
cash pays it, is owed back, or is a second payment. Staff get the note and the
alert of cash owed back, and the alert of cash that the order does not need.
Cash the ledger holds for another order is not booked, and the run ends as
failed; the order's other parcel is booked all the same, as its courier's own
report would. An order that was paid with nothing on its ledger is left alone.

The run goes order by order. The parcels of one, their numbers and their proof
are read under its locks, never before them, and the dry run judges them there
by the rule that books them, so it lists what ``--apply`` does.

The customer gets no email or notification about the order. One whose order is
completed by it gets the points of any completed order, and is told when they
reach a new loyalty tier.

A command and not a task: it repairs what is past, and somebody should read
the list first. A dry run unless ``--apply``; run again, it finds nothing.
"""

from collections.abc import Iterator
from typing import Any

from django import db
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import QuerySet

from core.management.tenant_mixin import TenantCommandMixin
from order.models.order import Order
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from shipping.interfaces import (
    ShippingCarrierInterface,
    registered_providers,
)
from shipping.locks import lock_order_and_shipments
from shipping.parcel_reports import record_collected_cash

#: What the cash means for its order, as a line says it. Never ``KNOWN``:
#: such cash is not unbooked.
OUTCOMES: dict[CashSettlement, str] = {
    CashSettlement.PAID: "pays the order",
    CashSettlement.AFTER_CLOSE: "owed back, the order had closed unpaid",
    CashSettlement.SECOND: "a second payment, its ledger has another",
    CashSettlement.ANOTHER_ORDERS: "NOT booked, the ledger has it for "
    "another order",
}


def _unbooked() -> Iterator[tuple[ShippingCarrierInterface, QuerySet[Any]]]:
    """The unbooked collections of each carrier that collects cash."""
    for carrier in registered_providers():
        shipments = carrier.unbooked_collections()
        if shipments is not None:
            yield carrier, shipments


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
        orders = {
            order_id
            for _carrier, shipments in _unbooked()
            for order_id in shipments.values_list("order_id", flat=True)
        }
        found = 0
        for order_id in sorted(orders):
            try:
                settled = self._settle(order_id, apply_changes=apply_changes)
            except Exception as exc:
                self._fail(f"order {order_id}: {exc}")
                continue
            for cash, settlement in settled:
                line = f"{cash}: {OUTCOMES[settlement]}"
                if settlement is CashSettlement.ANOTHER_ORDERS:
                    self._fail(line)
                    continue
                found += 1
                self.stdout.write(f"  {line}")
        self.stdout.write(
            f"{db.connection.schema_name}: {found} collection(s) "
            + ("booked." if apply_changes else "to book (dry run).")
        )

    def _fail(self, what: str) -> None:
        self.stderr.write(self.style.ERROR(f"  {what}"))
        self._failures.append(f"{db.connection.schema_name}/{what}")

    @staticmethod
    @transaction.atomic
    def _settle(
        order_id: int, *, apply_changes: bool
    ) -> list[tuple[str, CashSettlement]]:
        """Each unbooked collection of the order and what booking it does. An
        error undoes them all; one that is refused (``ANOTHER_ORDERS``) is an
        answer about that parcel, and the others stand."""
        # ``FOR UPDATE`` first, as every settlement takes it: the lock an admin
        # save takes is weaker, and raising it later can deadlock.
        order = Order.objects.select_for_update().get(pk=order_id)
        lock_order_and_shipments(order_id)
        collected = [
            (carrier, shipment, carrier.collected_cash(shipment))
            for carrier, shipments in _unbooked()
            for shipment in shipments.filter(order=order)
        ]
        names = [
            f"order {order_id}: {order.status}, payment "
            f"{order.payment_status}, parcel {cash.reference} "
            f"({carrier.code}), {cash.amount.amount} {cash.amount.currency}"
            for carrier, _shipment, cash in collected
        ]
        if apply_changes:
            settlements = []
            for _carrier, shipment, cash in collected:
                shipment.order = order
                settlements.append(
                    record_collected_cash(
                        shipment, cash, silent_for_customer=True
                    )
                )
        else:
            settlements = OfflineSettlementService.cash_settlements(
                order, [cash for _carrier, _shipment, cash in collected]
            )
        return list(zip(names, settlements, strict=True))
