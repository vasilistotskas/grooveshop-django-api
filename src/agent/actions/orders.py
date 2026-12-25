"""An order's status and tracking, forward only, for a person to confirm.

Both reach the customer (an email, a message in their account), so both are tier C. Canceling, returning
and refunding move money, stock or loyalty points and stay in the admin, as
do amounts and the customer's details.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from rest_framework import serializers, status
from rest_framework.exceptions import APIException
from rest_framework.relations import PrimaryKeyRelatedField

from agent.actions.inputs import LabelledChoiceField, locked
from agent.actions.order_reads import AGENT_STATUSES, next_statuses
from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_ORDERS_WRITE
from loyalty.services import LoyaltyService
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle.service import OrderLifecycleService
from order.lifecycle.tracking import add_tracking_info
from order.models.order import Order
from order.tasks.email import SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG
from shipping.services import ShippingService

#: The statuses tracking may land on: an order still waiting for its payment
#: must not be shipped by it.
TRACKING_STATUSES = (OrderStatus.PROCESSING, OrderStatus.SHIPPED)

INVALID_TRANSITION = "invalid_status_transition"
ORDER_NOT_READY = "order_not_ready_for_tracking"
ORDER_HAS_VOUCHER = "order_has_voucher"


class StatusNotAllowed(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = INVALID_TRANSITION

    def __init__(self, current: str, allowed: list[str]) -> None:
        super().__init__(
            _("This order is %(current)s and can move to: %(allowed)s.")
            % {
                "current": OrderStatus(current).label,
                "allowed": ", ".join(
                    str(OrderStatus(value).label) for value in allowed
                )
                or "-",
            }
        )


class OrderNotReady(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = ORDER_NOT_READY
    default_detail = _(
        "Tracking is added to an order in processing or shipped. Move it "
        "there first."
    )


class OrderHasVoucher(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = ORDER_HAS_VOUCHER
    default_detail = _(
        "This order has a courier voucher from this store, so its tracking "
        "number is already there."
    )


def _order_field() -> serializers.Field:
    return PrimaryKeyRelatedField(
        queryset=Order.objects.all(),
        label=_("Order"),
        help_text=_("The id of the order, as list_orders gives."),
    )


class SetOrderStatusInputSerializer(serializers.Serializer):
    order = _order_field()
    status = LabelledChoiceField(
        choices=[(value.value, value.label) for value in AGENT_STATUSES],
        labels=dict(OrderStatus.choices),
        label=_("Status"),
        help_text=_(
            "The status to move to; get_order_next_statuses says which are "
            "open."
        ),
    )


class AddTrackingInputSerializer(serializers.Serializer):
    order = _order_field()
    tracking_number = serializers.CharField(
        max_length=255,
        label=_("Tracking Number"),
        help_text=_("The courier's tracking number."),
    )
    shipping_carrier = serializers.CharField(
        max_length=255,
        label=_("Shipping Carrier"),
        help_text=_("The courier's name."),
    )


class OrderOutputSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    status = serializers.CharField()
    tracking_number = serializers.CharField()
    shipping_carrier = serializers.CharField()


def _locked_order(order: Order) -> Order:
    return locked(Order.objects.all(), order, "order")


def status_now(data: dict[str, Any]) -> dict[str, Any]:
    order = _locked_order(data["order"])
    allowed = next_statuses(order)
    if data["status"] not in allowed:
        raise StatusNotAllowed(order.status, allowed)
    return {"status": order.status, "payment_status": order.payment_status}


def set_order_status(user: Any, data: dict[str, Any]) -> Order:
    return OrderLifecycleService.update_order_status(
        _locked_order(data["order"]), data["status"]
    )


def tracking_now(data: dict[str, Any]) -> dict[str, Any]:
    order = _locked_order(data["order"])
    if order.status not in TRACKING_STATUSES:
        raise OrderNotReady()
    if ShippingService.has_live_voucher(order):
        raise OrderHasVoucher()
    return {
        "status": order.status,
        "payment_status": order.payment_status,
        "tracking_number": order.tracking_number,
        "shipping_carrier": order.shipping_carrier,
    }


def add_tracking(user: Any, data: dict[str, Any]) -> Order:
    with transaction.atomic():
        return add_tracking_info(
            _locked_order(data["order"]),
            data["tracking_number"],
            data["shipping_carrier"],
        )


def _payment(order: Order) -> StrOrPromise:
    """What is known of the order's payment: shown for every move, since an
    unpaid or refunded order moves as a paid one does."""
    if order.payment_status == PaymentStatus.COMPLETED:
        return _("Its payment is received.")
    if (
        order.payment_status == PaymentStatus.PENDING
        and order.pay_way is not None
        and order.pay_way.is_collected_on_delivery
    ):
        return _("It is paid on delivery, and not collected yet.")
    return _("Its payment is not recorded as received: %(status)s.") % {
        "status": order.get_payment_status_display()
    }


def _account_message(order: Order) -> list[StrOrPromise]:
    """The in-app message of ``notify_order_status_changed_live``, sent as
    the order moves to shipped, delivered or completed."""
    if order.served_as_guest:
        return []
    return [_("The customer gets a message about it in their store account.")]


def _points(order: Order) -> list[StrOrPromise]:
    """What completing an order gives (``loyalty.tasks.process_order_points``)."""
    if not order.user_id or not LoyaltyService.is_enabled():
        return []
    return [
        _(
            "The customer can be given the order's loyalty points, and a "
            "referral reward waiting for their first order can be paid."
        )
    ]


_SHIPPED_RECEIPT = _(
    "The order's receipt can be issued and sent to myDATA when it ships."
)


def _shipping_email(order: Order, *, tracked: bool) -> StrOrPromise:
    """What the customer hears of the parcel: one email, once the order is
    shipped and has its tracking (``send_shipping_notification_email``)."""
    if order.metadata.get(SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG):
        return _(
            "The shipping email of this order was sent already, or your "
            "store had it turned off then, so the customer gets no other."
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


def status_effects(data: dict[str, Any]) -> list[StrOrPromise]:
    order = data["order"]
    target = data["status"]
    effects = [_payment(order)]
    if target == OrderStatus.PROCESSING:
        return effects
    if target == OrderStatus.SHIPPED:
        tracked = bool(order.tracking_number and order.shipping_carrier)
        effects.append(_shipping_email(order, tracked=tracked))
    else:
        effects.append(
            _(
                "The customer is emailed, unless your store turned that "
                "email off."
            )
        )
    effects += _account_message(order)
    if target == OrderStatus.SHIPPED:
        effects.append(_SHIPPED_RECEIPT)
    if target == OrderStatus.COMPLETED:
        effects += _points(order)
    return effects


def tracking_effects(data: dict[str, Any]) -> list[StrOrPromise]:
    order = data["order"]
    effects = [_payment(order), _shipping_email(order, tracked=True)]
    if order.status == OrderStatus.PROCESSING:
        effects += [
            _("The order moves to shipped."),
            *_account_message(order),
            _SHIPPED_RECEIPT,
        ]
    return effects


SET_ORDER_STATUS = Action(
    name="set_order_status",
    title=_("Move an order to its next status"),
    description=_(
        "Asks to move an order forward: processing, shipped, delivered or "
        "completed. A move the order's status does not allow is refused "
        "(invalid_status_transition). The customer is emailed when it is "
        "delivered or completed, and when it ships once it has a tracking "
        "number, unless the store turned that email off; one with an account "
        "also gets a message there each of those times, and completing can "
        "give them loyalty points and pay a referral reward. An order whose "
        "payment changes before the approval has to be asked for again. "
        "Canceling, returns and refunds are done in the admin. Nothing changes until a person "
        "approves it there."
    ),
    scope=SCOPE_STAFF_ORDERS_WRITE,
    permission="order.change_order",
    tier=Tier.C,
    input_serializer=SetOrderStatusInputSerializer,
    output_serializer=OrderOutputSerializer,
    run=set_order_status,
    current_state=status_now,
    effects=status_effects,
    destructive_hint=True,
    idempotent_hint=True,
    audit_fields=("order",),
)

ADD_TRACKING = Action(
    name="add_tracking",
    title=_("Add an order's tracking number"),
    description=_(
        "Asks to add a courier and tracking number to an order in processing, "
        "which moves it to shipped, or to one already shipped. The customer "
        "gets one shipping email: a number changed after it went out is not "
        "emailed. One with an account also gets a message there when the "
        "order moves to shipped. An order with a courier voucher from this store already "
        "has its number. "
        "Nothing changes until a person approves it in the store admin."
    ),
    scope=SCOPE_STAFF_ORDERS_WRITE,
    permission="order.change_order",
    tier=Tier.C,
    input_serializer=AddTrackingInputSerializer,
    output_serializer=OrderOutputSerializer,
    run=add_tracking,
    current_state=tracking_now,
    effects=tracking_effects,
    destructive_hint=True,
    idempotent_hint=True,
    audit_fields=("order",),
)

ACTIONS: tuple[Action, ...] = (SET_ORDER_STATUS, ADD_TRACKING)
