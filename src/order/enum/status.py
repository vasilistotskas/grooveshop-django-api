from django.db import models
from django.utils.translation import gettext_lazy as _


class OrderStatus(models.TextChoices):
    PENDING = "PENDING", _("Pending")
    PROCESSING = "PROCESSING", _("Processing")
    SHIPPED = "SHIPPED", _("Shipped")
    DELIVERED = "DELIVERED", _("Delivered")
    COMPLETED = "COMPLETED", _("Completed")
    CANCELED = "CANCELED", _("Canceled")
    RETURNED = "RETURNED", _("Returned")
    REFUNDED = "REFUNDED", _("Refunded")

    @classmethod
    def get_active_statuses(cls) -> list[OrderStatus]:
        return [cls.PENDING, cls.PROCESSING, cls.SHIPPED, cls.DELIVERED]

    @classmethod
    def get_final_statuses(cls) -> list[OrderStatus]:
        return [cls.COMPLETED, cls.CANCELED, cls.REFUNDED]

    @classmethod
    def get_status_groups(cls) -> dict[str, list[OrderStatus]]:
        return {
            "active": cls.get_active_statuses(),
            "final": cls.get_final_statuses(),
            "in_transit": [cls.SHIPPED],
            "needs_processing": [cls.PENDING, cls.PROCESSING],
        }


class PaymentStatus(models.TextChoices):
    PENDING = "PENDING", _("Pending")
    PROCESSING = "PROCESSING", _("Processing")
    COMPLETED = "COMPLETED", _("Completed")
    FAILED = "FAILED", _("Failed")
    REFUNDED = "REFUNDED", _("Refunded")
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED", _("Partially Refunded")
    CANCELED = "CANCELED", _("Canceled")


PAYMENT_CLOSING_STATUSES: frozenset[str] = frozenset(
    {OrderStatus.CANCELED, OrderStatus.RETURNED}
)
"""The order statuses after which no payment will ever be collected.

An order that reaches one of these while still unpaid owes nothing, so
``Order.save()`` settles its ``payment_status`` to CANCELED on the
transition (``Order.settle_unpaid_payment``). A paid order is left to
the refund: REFUNDED is the exit for money that actually moved.
"""

DISPATCHED_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
        OrderStatus.COMPLETED,
        OrderStatus.RETURNED,
        OrderStatus.REFUNDED,
    }
)
"""The order statuses an order only reaches after the parcel left.

The first save into one of them stamps ``Order.shipped_at``: the moment
the sale is earned (``order.reporting.turnover``). REFUNDED belongs here because its
only way in is RETURNED, a parcel that came back. A paid order canceled
before it shipped (CANCELED, whose money is refunded on ``payment_status``)
never reaches one.
"""

NOT_SHIPPED_STATUSES: frozenset[str] = frozenset(
    {OrderStatus.PENDING, OrderStatus.PROCESSING}
)
"""The order statuses in which the parcel, as far as the order says, is still
in the store."""

STATUSES_NO_REPORT_MOVES: frozenset[str] = frozenset(
    {
        OrderStatus.DELIVERED,
        OrderStatus.COMPLETED,
        OrderStatus.CANCELED,
        OrderStatus.RETURNED,
        OrderStatus.REFUNDED,
    }
)
"""The order statuses a courier's report on its parcel does not take an order
out of: the parcel arrived, came back or was not to leave."""

RETURN_HANDLING_STATUSES: frozenset[str] = frozenset(
    {OrderStatus.DELIVERED, OrderStatus.COMPLETED, OrderStatus.RETURNED}
)
"""The order statuses in which staff handle what a customer sent back.

A delivered order is where a return (the EU 14-day right of withdrawal)
starts; staff refund its payment (``RefundService.refund_order``, the admin
"Refund" action) and restock the returned units
(``OrderItemViewSet.restock``) from DELIVERED, COMPLETED or RETURNED.
Before delivery a customer cancels instead.
"""

RECEIVED_STATUSES: frozenset[str] = frozenset(
    {OrderStatus.DELIVERED, OrderStatus.COMPLETED}
)
"""The order statuses in which the customer has the goods, so whoever brought
them has taken a payment on delivery. An order can be COMPLETED unpaid: staff
complete one whatever its payment."""

ORDER_STATUSES_SHIPPING_NOTHING: frozenset[str] = frozenset(
    {OrderStatus.CANCELED, OrderStatus.REFUNDED}
)
"""The order statuses in which no parcel is to leave: the order was
canceled, or it came back and was refunded. ``Order.ships_nothing``."""

PAYMENT_STATUSES_KEEPING_NOTHING: frozenset[str] = frozenset(
    {PaymentStatus.REFUNDED, PaymentStatus.CANCELED}
)
"""The payment states in which the store keeps nothing of the payment: all
of it went back, or none was ever collected. An order in one of them ships
nothing, whatever its own status: a full refund does not move the order
(``PaymentLedger.refund_status``), so a refunded order can still read
PROCESSING. ``Order.ships_nothing``."""

SETTLED_PAYMENT_STATUSES: frozenset[str] = frozenset(
    {
        PaymentStatus.COMPLETED,
        PaymentStatus.REFUNDED,
        PaymentStatus.PARTIALLY_REFUNDED,
        PaymentStatus.CANCELED,
    }
)
"""The payment states that are financially final.

Nothing may move an order OUT of one of these on the strength of a
provider report. Providers do not guarantee delivery order, and a
refund lives on the charge rather than the intent — so a refunded
Stripe order still reports its intent as ``succeeded`` forever.

Defined here, beside the enum, because all three enforcement points
need it: the Viva webhook, ``PaymentSettlementService`` and ``PayWayService``.
"""

CHARGED_PAYMENT_STATUSES: frozenset[str] = frozenset(
    {
        PaymentStatus.COMPLETED,
        PaymentStatus.REFUNDED,
        PaymentStatus.PARTIALLY_REFUNDED,
    }
)
"""The settled payment states in which the customer's money was taken,
kept or refunded since. ``CANCELED`` is settled too, but nothing was
charged and the order can still be paid (a retry starts from it).
"""
