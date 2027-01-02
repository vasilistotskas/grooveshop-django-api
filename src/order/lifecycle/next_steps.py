"""An order's next step forward, and what it sets off.

One set of rules for everyone who moves an order by hand: staff on the
order's page (``order.admin.order_next_step``) and an AI app that asks for a
move (``agent.actions.orders``). Canceling, returning and refunding move
money, stock or loyalty points and are not steps forward.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from loyalty.services import LoyaltyService
from order.accounting.mydata import config as mydata_config
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import (
    SETTLED_PAYMENT_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.lifecycle.confirmation import payment_went_through
from order.lifecycle.service import ALLOWED_TRANSITIONS
from order.models.order import Order
from order.payments.offline_settlement import OfflineSettlementService
from order.payments.payment_ledger import PaymentLedger
from order.tasks.shipping_email import shipping_email_settled
from shipping.services import ShippingService
from shipping.voucher_requests import REQUEST_WILL_BE_DROPPED, drops_a_request

#: The button that records money no provider or courier of ours reports.
CONFIRM_PAYMENT = _("Confirm payment received")

FORWARD_STATUSES: tuple[OrderStatus, ...] = (
    OrderStatus.PROCESSING,
    OrderStatus.SHIPPED,
    OrderStatus.DELIVERED,
    OrderStatus.COMPLETED,
)


def next_statuses(order: Order) -> list[OrderStatus]:
    """The statuses forward *order* may move to now: none for one that is
    not to be sent (:func:`why_not_sent`), while a parcel that already left
    still arrives."""
    if why_not_sent(order) is not None:
        return []
    return [
        status
        for status in FORWARD_STATUSES
        if status in ALLOWED_TRANSITIONS[OrderStatus(order.status)]
    ]


def why_not_sent(order: Order) -> StrOrPromise | None:
    """Why an order that has not left is neither prepared nor sent
    (``Order.ships_nothing``), or ``None`` when it is."""
    if (
        order.status not in (OrderStatus.PENDING, OrderStatus.PROCESSING)
        or not order.ships_nothing
    ):
        return None
    if order.payment_status == PaymentStatus.REFUNDED:
        return _(
            "This order is not to be sent: its payment went back to the "
            "customer in full."
        )
    return _(
        "This order is not to be sent: its online payment was canceled and "
        "nothing was collected."
    )


def voucher_to_cancel(order: Order) -> StrOrPromise | None:
    """What staff do about the courier voucher of an order that is not to be
    sent (:func:`why_not_sent`), or ``None``: nothing cancels it by itself,
    and its courier delivers the parcel and collects what the voucher says."""
    if why_not_sent(order) is None or not ShippingService.has_live_voucher(
        order
    ):
        return None
    return _(
        "The order has a courier voucher, or one was just asked for. Cancel it "
        "on the order's courier shipment, so that no parcel leaves and no "
        "courier asks the customer for cash."
    )


def staff_steps(order: Order) -> list[OrderStatus]:
    """The steps staff are offered on the order's page, the next one first.
    Shipping is one act for them, so a pending order can also ship, through
    processing (``order.lifecycle.tracking.advance_to_shipped``)."""
    steps = next_statuses(order)
    if steps == [OrderStatus.PROCESSING]:
        steps.append(OrderStatus.SHIPPED)
    return steps


def cash_to_confirm(order: Order) -> bool:
    """Whether the next step of *order* is that staff record its cash on
    delivery: the customer has the goods, and no courier of ours reports the
    cash (``OfflineSettlementService.why_not_confirmed``). Recording it
    completes a delivered order; one completed before it was paid keeps its
    status."""
    return (
        order.pay_way is not None
        and order.pay_way.is_collected_on_delivery
        and OfflineSettlementService.why_not_confirmed(order) is None
    )


def payment_note(order: Order) -> StrOrPromise:
    """What is known of the order's payment: an unpaid or refunded order
    moves as a paid one does."""
    if order.is_paid:
        return _("Its payment is received.")
    if payment_went_through(order):
        return _(
            "Its payment was received, and part of it went back to the "
            "customer."
        )
    if order.payment_status == PaymentStatus.REFUNDED:
        return _("Its payment went back to the customer.")
    # A card that was refused before the order was sent for cash says nothing
    # of the cash.
    if (
        order.payment_status not in SETTLED_PAYMENT_STATUSES
        and order.pay_way is not None
        and order.pay_way.is_collected_on_delivery
    ):
        return _("It is paid on delivery, and not collected yet.")
    return _("Its payment is not recorded as received: %(status)s.") % {
        "status": order.get_payment_status_display()
    }


def dispute_note(order: Order) -> list[StrOrPromise]:
    """A dispute open on the order's payment: a warning, not a refusal. Goods
    sent meanwhile may not be paid for, and proof of sending can win it."""
    if not PaymentLedger.dispute_open(order, order.metadata):
        return []
    return [
        _(
            "A dispute is open on its payment: the customer's bank may take "
            "the money back."
        )
    ]


def account_message(order: Order) -> list[StrOrPromise]:
    """The in-app message of ``notify_order_status_changed_live``, sent as
    the order moves to shipped, delivered or completed."""
    if order.served_as_guest:
        return []
    return [_("The customer gets a message about it in their store account.")]


def points_given(order: Order) -> list[StrOrPromise]:
    """What completing an order gives (``loyalty.tasks.process_order_points``)."""
    if not order.user_id or not LoyaltyService.is_enabled():
        return []
    return [
        _(
            "The customer can be given the order's loyalty points, and a "
            "referral reward waiting for their first order can be paid."
        )
    ]


def shipping_receipt(order: Order) -> list[StrOrPromise]:
    """The receipt of a shipped order, for a store whose receipts the
    platform issues and an order that gets one."""
    if (
        order.document_type != OrderDocumentTypeEnum.RECEIPT.value
        or not mydata_config.load_config().is_ready()
    ):
        return []
    return [
        _("The order's receipt can be issued and sent to myDATA when it ships.")
    ]


def shipping_email(order: Order, *, tracked: bool | None) -> StrOrPromise:
    """What the customer hears of the parcel: one email, once the order is
    shipped and has its tracking (``send_shipping_notification_email``).
    *tracked* is ``None`` while it is still being asked for."""
    if shipping_email_settled(order):
        return _(
            "The shipping email of this order was sent already, or your "
            "store had it turned off then, so the customer gets no other."
        )
    if tracked is None:
        return _(
            "With a courier and a tracking number, the customer is emailed "
            "both, unless your store turned that email off."
        )
    if not tracked:
        return _(
            "The customer is not emailed that it shipped until a tracking "
            "number is added."
        )
    return _(
        "The customer is emailed the tracking number, unless your store "
        "turned that email off."
    )


def dropped_request(order: Order) -> list[StrOrPromise]:
    """The voucher still to be requested, which shipping *order* now ends."""
    return [REQUEST_WILL_BE_DROPPED] if drops_a_request(order) else []


def step_effects(
    order: Order, target: str, *, tracked: bool | None
) -> list[StrOrPromise]:
    """What moving *order* to *target* sets off, besides what is known of
    its payment (:func:`payment_note`). *tracked*: it has its courier and
    tracking number once it moved, or ``None`` while they are asked for."""
    if target == OrderStatus.PROCESSING:
        return []
    if target == OrderStatus.SHIPPED:
        return [
            shipping_email(order, tracked=tracked),
            *dropped_request(order),
            *account_message(order),
            *shipping_receipt(order),
        ]
    effects = [
        _("The customer is emailed, unless your store turned that email off."),
        *account_message(order),
    ]
    if target == OrderStatus.COMPLETED:
        effects += points_given(order)
    return effects
