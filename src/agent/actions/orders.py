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
from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_ORDERS_WRITE
from order.edit_rules import TrackingRefusal, tracking_refusal
from order.enum.status import OrderStatus
from order.lifecycle.next_steps import (
    FORWARD_STATUSES,
    dispute_note,
    next_statuses,
    payment_note,
    shipping_email,
    step_effects,
)
from order.lifecycle.service import OrderLifecycleService
from order.lifecycle.tracking import add_tracking_info
from order.models.order import Order
from order.tasks.shipping_email import (
    has_tracking_to_send,
)
from shipping.voucher_requests import drops_a_request

#: The statuses tracking may land on: an order still waiting for its payment
#: must not be shipped by it.
TRACKING_STATUSES = (OrderStatus.PROCESSING, OrderStatus.SHIPPED)

INVALID_TRANSITION = "invalid_status_transition"
ORDER_NOT_READY = "order_not_ready_for_tracking"


class StatusNotAllowed(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = INVALID_TRANSITION

    def __init__(self, current: str, allowed: list[OrderStatus]) -> None:
        super().__init__(
            _("This order is %(current)s and can move to: %(allowed)s.")
            % {
                "current": OrderStatus(current).label,
                "allowed": ", ".join(str(each.label) for each in allowed)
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


class TrackingNotAllowed(APIException):
    status_code = status.HTTP_409_CONFLICT

    def __init__(self, refusal: TrackingRefusal) -> None:
        super().__init__(refusal.message, refusal.code)


def _order_field() -> serializers.Field:
    return PrimaryKeyRelatedField(
        queryset=Order.objects.all(),
        label=_("Order"),
        help_text=_("The id of the order, as list_orders gives."),
    )


class SetOrderStatusInputSerializer(serializers.Serializer):
    order = _order_field()
    status = LabelledChoiceField(
        choices=[(value.value, value.label) for value in FORWARD_STATUSES],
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


def _dropped_by(order: Order, target: str) -> dict[str, bool]:
    """Whether moving *order* to *target* ends the request for its voucher: a
    part of what the person approves, so one made since refuses the move."""
    if target != OrderStatus.SHIPPED:
        return {}
    return {"drops_voucher_request": drops_a_request(order)}


def status_now(data: dict[str, Any]) -> dict[str, Any]:
    order = _locked_order(data["order"])
    allowed = next_statuses(order)
    if data["status"] not in allowed:
        raise StatusNotAllowed(order.status, allowed)
    return {
        "status": order.status,
        "payment_status": order.payment_status,
        **_dropped_by(order, data["status"]),
    }


def set_order_status(user: Any, data: dict[str, Any]) -> Order:
    return OrderLifecycleService.update_order_status(
        _locked_order(data["order"]), data["status"]
    )


def tracking_now(data: dict[str, Any]) -> dict[str, Any]:
    order = _locked_order(data["order"])
    if order.status not in TRACKING_STATUSES:
        raise OrderNotReady()
    allowed = next_statuses(order)
    if order.status == OrderStatus.PROCESSING and not allowed:
        # It is not to be sent, and tracking would ship it.
        raise StatusNotAllowed(order.status, allowed)
    if refusal := tracking_refusal(
        order, data["tracking_number"], data["shipping_carrier"]
    ):
        raise TrackingNotAllowed(refusal)
    return {
        "status": order.status,
        "payment_status": order.payment_status,
        **_dropped_by(order, OrderStatus.SHIPPED),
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


def status_effects(data: dict[str, Any]) -> list[StrOrPromise]:
    order = data["order"]
    return [
        payment_note(order),
        *dispute_note(order),
        *step_effects(
            order, data["status"], tracked=has_tracking_to_send(order)
        ),
    ]


def tracking_effects(data: dict[str, Any]) -> list[StrOrPromise]:
    order = data["order"]
    if order.status != OrderStatus.PROCESSING:
        return [
            payment_note(order),
            *dispute_note(order),
            shipping_email(order, tracked=True),
        ]
    email, *others = step_effects(order, OrderStatus.SHIPPED, tracked=True)
    return [
        payment_note(order),
        *dispute_note(order),
        email,
        _("The order moves to shipped."),
        *others,
    ]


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
