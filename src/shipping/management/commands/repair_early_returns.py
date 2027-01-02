"""Set right the orders that were returned while their parcel could still be
delivered, and then was (#1482).

Until that fix BOX NOW's ``expired``, ``missing`` and ``lost`` made an order
RETURNED at once and closed its cash on delivery payment. A customer who
collected the parcel after that has the goods and paid for them.

Each gets the cash its courier collected on the ledger, unless it is there, and
then the one way out of an order that closed unpaid: "The customer kept the
goods" (``order.lifecycle.kept_goods``), which puts the sale, its receipt, the
payment, the status and the stock back together. The courier's record is the
word a staff member gives there that the parcel was delivered; that the goods
stayed it cannot say. So an order with units that staff restocked is listed with
the reason, and nothing of it changes; so is one which that step refuses, whose
cash is not its own, or which never closed unpaid.

The dry run books the cash too, judges by the same code, says what the step
does, and takes the booking back: it lists what ``--apply`` does.

Run it before ``book_collected_cash``, which would book the same cash as owed
back and ask staff to refund it. Run after it, it does the same.

A command and not a task: it repairs what is past, and somebody should read
the list first. A dry run unless ``--apply``. Run again, it finds only what it
left alone.
"""

from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any

from django import db
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from core.management.tenant_mixin import TenantCommandMixin
from core.utils.i18n import store_language
from emails.models import EmailLog
from emails.optout import address_hash
from emails.status import Status
from order.emails.context import STATUS_EMAIL_KEYS
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle import kept_goods
from order.lifecycle.kept_goods import Document
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments.offline_settlement import (
    CashSettlement,
    CollectedCash,
    OfflineSettlementService,
)
from order.payments.payment_ledger import PaymentLedger
from order.payments.stored_value import StoredValues
from shipping.followed_parcel import order_follows
from shipping.interfaces import (
    ShippingCarrierInterface,
    registered_providers,
)
from shipping.locks import lock_order_and_shipments


def _early_returns() -> Iterator[
    tuple[ShippingCarrierInterface, QuerySet[Any]]
]:
    """The early returns of each carrier that reports a parcel as late."""
    for carrier in registered_providers():
        shipments = carrier.early_returns()
        if shipments is not None:
            yield carrier, shipments


def _refusal(
    order: Order,
    shipment: Any,
    cash: CollectedCash,
    booked: CashSettlement,
    *,
    all_back: bool,
) -> StrOrPromise | None:
    """Why *order* is left alone, its *cash* on the ledger, or ``None``.
    *all_back*: everything paid for it had gone back before that cash."""
    if not order_follows(shipment):
        return f"it follows another parcel, {order.tracking_number}"
    if booked is CashSettlement.ANOTHER_ORDERS:
        owner = OfflineSettlementService.collection_owner(cash)
        return f"the ledger has this cash for order {owner}"
    if order.closed_unpaid_at is None:
        return _paid_before_its_return(order, booked, all_back=all_back)
    if (why := kept_goods.refusal(order)) is not None:
        return why
    if unclear := kept_goods.describe(order).unclear:
        # The page offers the step and the refund by what the ledger holds, and
        # this run takes its booking back.
        first = (
            ""
            if booked is CashSettlement.KNOWN
            else "its page offers neither yet: book the cash first with "
            "“book_collected_cash --apply”. Then, "
        )
        return (
            f"staff put units back into stock ({_named(unclear)}) that no "
            f"refund names, so the goods may have come back after the "
            f"delivery. {first}if the customer kept them, press “The customer "
            "kept the goods” on the order's page; if not, refund the cash there"
        )
    return None


def _named(lines: Iterable[kept_goods.RestockedLine]) -> str:
    return ", ".join(f"{line.restocked} of “{line.name}”" for line in lines)


def _paid_before_its_return(
    order: Order, booked: CashSettlement, *, all_back: bool
) -> str:
    """An order that was paid by then, online for one: returning it took
    nothing of its sale back, so there is no sale to put back. What staff did
    to it since is theirs to finish."""
    also = (
        ". The courier's cash is a second payment, which this run does not "
        "book: “book_collected_cash --apply” does, with its alert"
        if booked is CashSettlement.SECOND
        else ""
    )
    restocked = kept_goods.restocked_lines(order)
    given_back = Money(
        PaymentLedger.refunded(order)
        + StoredValues.stored_value(order).returned,
        order.amount_due.currency,
    )
    if not restocked and not given_back:
        return (
            "it was paid before it was returned, and nothing went back since: "
            "its payment, receipt, stock and turnover stand as they should. "
            "Only its status is wrong, and nothing changes that: do not refund "
            f"it for it, and give the points it would have earned by hand{also}"
        )
    facts = [
        f"staff put units back into stock ({_named(restocked)})"
        if restocked
        else "no unit is back in stock",
        f"{given_back.amount} {given_back.currency} went back to the customer"
        if given_back
        else "no money went back to the customer",
    ]
    if not all_back:
        what_to_do = (
            "Refund or restock the rest on the order's page, or leave it"
        )
    elif booked is CashSettlement.SECOND:
        what_to_do = (
            "If they do, the courier's cash is what they paid for them: once it "
            "is booked, press “The customer kept the goods” on the order's page. "
            "If not, refund it there"
        )
    else:
        what_to_do = (
            "If they do, they have the payment as well: ask for the goods or "
            "the payment"
        )
    return (
        "it was paid before it was returned, and its parcel was delivered. "
        f"Since then {' and '.join(facts)}. Find out from the customer whether "
        f"they have the goods. {what_to_do}{also}"
    )


def _told_at(order: Order) -> datetime | None:
    """When the customer was first told that *order* was returned, by the log of
    the emails: the row of one that reached the provider, and did not come
    back. ``None`` when there is none. The order's mark does not say it: it is
    kept as well when the email was skipped. A row names no order, so it is
    found by its type, the address and the number in its subject."""
    return (
        EmailLog.objects.filter(
            type_key=STATUS_EMAIL_KEYS[OrderStatus.RETURNED],
            status__in=(Status.SENT, Status.DELIVERED, Status.COMPLAINED),
            recipient_hash=address_hash(order.email),
            subject__regex=rf"#{order.pk}(\D|$)",
            is_test=False,
        )
        .order_by("sent_at")
        .values_list("sent_at", flat=True)
        .first()
    )


def _effects(
    order: Order, cash: CollectedCash, booked: CashSettlement
) -> list[str]:
    """What the step does to *order*, its *cash* on the ledger, by the order
    as it is."""
    sale = kept_goods.describe(order)
    effects = [
        f"cash: {cash.amount.amount} {cash.amount.currency}, "
        + (
            "on the ledger already"
            if booked is CashSettlement.KNOWN
            else "put on the ledger"
        ),
        (
            f"payment: {PaymentLedger.refund_status(order)}, the store holds "
            f"{sale.held.amount} {sale.held.currency}"
        ),
        "order: DELIVERED, and COMPLETED if nothing of the payment went back",
        "document: "
        + {
            Document.NEW: "a new receipt, issued and emailed to the customer",
            Document.NEW_BY_HAND: "a new receipt, for the store to issue on "
            "the order's page",
            Document.FIRST: "the first receipt stands",
            Document.BY_THE_STORE: "none from the platform: the store issues "
            "the sale's itself",
        }[sale.document],
        (
            "turnover: the sale counts from today; the month the order closed in "
            "stays as it is"
        ),
        "stock: as it is, no unit that the customer kept had gone back",
        "points: as for any completed order",
        (
            "customer: no email about the order; a request for a review as after "
            "any delivery, if the store sends them"
        ),
    ]
    if (told_at := _told_at(order)) is not None:
        effects.append(
            f"tell them: on {timezone.localtime(told_at):%Y-%m-%d} the "
            "customer was told that the order was returned, and nobody has "
            "told them otherwise. The order's history says so to staff"
        )
    if sale.gift_card_returned or sale.points_returned:
        effects.append(
            f"stays with the customer: {sale.gift_card_returned.amount} "
            f"{sale.gift_card_returned.currency} on a gift card, "
            f"{sale.points_returned} point(s)"
        )
    return effects


def _note(order: Order, number: str, delivered_at: datetime) -> str:
    """What staff read in the history of *order*."""
    with translation.override(store_language()):
        said = [
            gettext(
                "The order was marked as returned while parcel %(number)s "
                "could still be delivered. On %(date)s the carrier delivered "
                "it."
            )
            % {
                "number": number,
                "date": date_format(delivered_at, "SHORT_DATETIME_FORMAT"),
            }
        ]
        if (told_at := _told_at(order)) is not None:
            said.append(
                gettext(
                    "On %(date)s the customer was told that the order was "
                    "returned, and nobody has told them otherwise. You may "
                    "want to write to them."
                )
                % {
                    "date": date_format(
                        timezone.localtime(told_at), "SHORT_DATE_FORMAT"
                    )
                }
            )
    return " ".join(said)


class Command(TenantCommandMixin, BaseCommand):
    help = (
        "Set right the orders returned while their parcel could still be "
        "delivered, and then was (dry run unless --apply)."
    )

    # Orders and shipments are tenant-schema tables. A suspended store is left
    # out: an order that moves starts work (its receipt, points, the agents'
    # events).
    require_tenant_scope = True

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Set them right. Without it the command only lists them.",
        )
        self.add_tenant_arguments(parser)

    def handle(self, *args, **options):
        self._failures: list[str] = []
        for ctx in self.iter_tenant_contexts(options):
            with ctx:
                self._handle_for_schema(apply_changes=options["apply"])
        # After every store: one order that fails keeps no other from it.
        if self._failures:
            raise CommandError("NOT set right: " + "; ".join(self._failures))

    def _handle_for_schema(self, *, apply_changes: bool) -> None:
        orders = {
            order_id
            for _carrier, shipments in _early_returns()
            for order_id in shipments.values_list("order_id", flat=True)
        }
        repaired = left = 0
        for order_id in sorted(orders):
            try:
                done = self._repair(order_id, apply_changes=apply_changes)
            except Exception as exc:
                what = f"order {order_id}: {exc}"
                self.stderr.write(self.style.ERROR(f"  {what}"))
                self._failures.append(f"{db.connection.schema_name}/{what}")
                continue
            repaired += done.count(True)
            left += done.count(False)
        self.stdout.write(
            f"{db.connection.schema_name}: {repaired} order(s) "
            + ("set right" if apply_changes else "to set right (dry run)")
            + f", {left} left alone."
        )

    @transaction.atomic
    def _repair(self, order_id: int, *, apply_changes: bool) -> list[bool]:
        """Whether the order is set right, for each early return it still is
        under its locks: one, or none."""
        # ``FOR UPDATE`` first, as every settlement takes it: the lock an admin
        # save takes is weaker, and raising it later can deadlock.
        order = Order.objects.select_for_update().get(pk=order_id)
        lock_order_and_shipments(order_id)
        done = []
        for carrier, shipments in _early_returns():
            for shipment in shipments.filter(order=order):
                shipment.order = order
                done.append(
                    self._put_back(
                        carrier, shipment, apply_changes=apply_changes
                    )
                )
        return done

    def _put_back(
        self,
        carrier: ShippingCarrierInterface,
        shipment: Any,
        *,
        apply_changes: bool,
    ) -> bool:
        order: Order = shipment.order
        delivered_at = timezone.localtime(carrier.last_reported_at(shipment))
        number = carrier.shipment_number(shipment)
        lines = [
            (
                f"order {order.pk}: {order.status}, payment "
                f"{order.payment_status}, parcel {number} ({carrier.code}) "
                f"delivered {delivered_at:%Y-%m-%d %H:%M}"
            )
        ]
        cash = carrier.collected_cash(shipment)
        with transaction.atomic():
            all_back = (
                PaymentLedger.refund_status(order) == PaymentStatus.REFUNDED
            )
            booked = OfflineSettlementService.settle_cod_payment(
                order,
                amount=cash.amount,
                provider=cash.provider,
                reference=cash.reference,
            )
            refused = _refusal(order, shipment, cash, booked, all_back=all_back)
            if refused is None:
                lines += _effects(order, cash, booked)
            else:
                lines[0] += f"; left alone: {refused}"
            if refused is None and apply_changes:
                OrderHistory.log_note(
                    order=order, note=_note(order, number, delivered_at)
                )
                kept_goods.customer_kept_the_goods(order)
            else:
                # The booking was made to be judged. Left for
                # ``book_collected_cash``, it comes with its alert.
                transaction.set_rollback(True)
        self.stdout.write("  " + "\n      ".join(lines))
        return refused is None
