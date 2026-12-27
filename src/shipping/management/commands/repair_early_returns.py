"""Set right the orders that were returned while their parcel could still be
delivered, and then was (#1482).

Until that fix BOX NOW's ``expired``, ``missing`` and ``lost`` made an order
RETURNED at once and closed its cash on delivery payment. A customer who
collected the parcel after that has the goods and paid for them, and nothing
takes an order back from there.

Each goes on as after an ordinary delivery: DELIVERED, the cash on its ledger,
COMPLETED, and with that its points
(``order.lifecycle.early_return.take_back``). The customer is not written to.
An order whose return led to more (a credited receipt, money or goods given
back) is listed with the reason and left alone.

Run it before ``book_collected_cash``, which books the same cash as owed back
and tells staff to refund it.

A command and not a task: it repairs what is past, and somebody should read
the list first. A dry run unless ``--apply``; run again, it finds nothing.
"""

from django import db
from django.core.management.base import BaseCommand
from django.db import transaction

from core.management.tenant_mixin import TenantCommandMixin
from order.lifecycle.early_return import take_back, why_it_stands
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from shipping.followed_parcel import order_follows
from shipping.interfaces import registered_providers
from shipping.locks import lock_with_order


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Set right the orders returned while their parcel could still be "
        "delivered, and then was (dry run unless --apply)."
    )

    # Orders and shipments are tenant-schema tables. A suspended store is left
    # out: an order that moves starts work (points, the agents' events).
    require_tenant_scope = True

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Set them right. Without it the command only lists them.",
        )
        self.add_tenant_arguments(parser)

    def handle(self, *args, **options):
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                self._handle_for_schema(apply_changes=options["apply"])

    def _handle_for_schema(self, *, apply_changes: bool) -> None:
        repaired = left = 0
        for carrier in registered_providers():
            early = carrier.early_returns()
            if early is None:
                continue
            for pk in early.order_by("order").values_list("pk", flat=True):
                with transaction.atomic():
                    shipment = lock_with_order(
                        early.model.objects.filter(pk=pk)
                    )
                    reason = self._repair(
                        carrier, shipment, apply_changes=apply_changes
                    )
                repaired += reason is None
                left += reason is not None
        self.stdout.write(
            f"{db.connection.schema_name}: {repaired} order(s) "
            + ("set right" if apply_changes else "to set right (dry run)")
            + f", {left} left alone."
        )

    def _repair(self, carrier, shipment, *, apply_changes: bool) -> str | None:
        """Set the order of *shipment* right, or say why it is left alone."""
        order = shipment.order
        was = f"{order.status}, payment {order.payment_status}"
        number = carrier.shipment_number(shipment)
        reason = (
            why_it_stands(order)
            if order_follows(shipment)
            else f"it follows another parcel, {order.tracking_number}"
        )
        if reason is None and apply_changes:
            take_back(order)
            carrier.apply_last_report(shipment)
            OrderLifecycleService.maybe_advance_to_completed(
                order, silent_for_customer=True
            )
            OrderHistory.log_note(
                order=order,
                note=(
                    f"Set right: the order had been marked as returned while "
                    f"parcel {number} could still be delivered, and "
                    f"{carrier.code} delivered it at "
                    f"{shipment.last_event_at:%Y-%m-%d %H:%M %Z}."
                ),
            )
        self.stdout.write(
            f"  order {order.pk}: {was}, parcel {number} ({carrier.code}) "
            "delivered"
            + (
                f"; left alone: {reason}"
                if reason
                else f" -> {order.status}, payment {order.payment_status}"
                if apply_changes
                else ""
            )
        )
        return reason
