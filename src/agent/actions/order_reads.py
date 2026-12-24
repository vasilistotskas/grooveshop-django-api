"""What an AI app may move an order to (django#991's writes)."""

from __future__ import annotations

from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.relations import PrimaryKeyRelatedField

from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_ORDERS_READ
from order.enum.status import OrderStatus
from order.lifecycle.service import ALLOWED_TRANSITIONS
from order.models.order import Order

#: The forward moves an AI app may ask for. Canceling, returning and
#: refunding move money, stock or loyalty points and stay in the admin.
AGENT_STATUSES: tuple[OrderStatus, ...] = (
    OrderStatus.PROCESSING,
    OrderStatus.SHIPPED,
    OrderStatus.DELIVERED,
    OrderStatus.COMPLETED,
)


def next_statuses(order: Order) -> list[str]:
    """The statuses an AI app may move *order* to now."""
    return [
        status.value
        for status in ALLOWED_TRANSITIONS.get(order.status, [])
        if status in AGENT_STATUSES
    ]


class GetOrderStatusesInputSerializer(serializers.Serializer):
    order = PrimaryKeyRelatedField(
        queryset=Order.objects.all(),
        help_text=_("The id of the order, as list_orders gives."),
    )


class OrderStatusesSerializer(serializers.Serializer):
    order = serializers.IntegerField(source="pk")
    status = serializers.CharField()
    next_statuses = serializers.SerializerMethodField()

    def get_next_statuses(self, order: Order) -> list[str]:
        return next_statuses(order)


def get_order_next_statuses(user: Any, data: dict[str, Any]) -> Order:
    return data["order"]


GET_ORDER_NEXT_STATUSES = Action(
    name="get_order_next_statuses",
    title=_("See what an order can move to"),
    description=_(
        "Reads an order's status and the statuses it can move to from there: "
        "processing, shipped, delivered or completed. Canceling, returns and "
        "refunds are done in the admin."
    ),
    scope=SCOPE_STAFF_ORDERS_READ,
    permission="order.view_order",
    tier=Tier.A,
    input_serializer=GetOrderStatusesInputSerializer,
    output_serializer=OrderStatusesSerializer,
    run=get_order_next_statuses,
    read_only=True,
    destructive_hint=False,
    idempotent_hint=True,
)

ACTIONS: tuple[Action, ...] = (GET_ORDER_NEXT_STATUSES,)
