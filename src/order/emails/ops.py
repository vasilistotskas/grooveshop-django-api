"""The alerts to the store's staff about a payment or a refund that needs a
person (``ops.*``): their subjects, builders and types.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from djmoney.money import Money

from emails.declare import staff_email
from emails.types import RenderEnv
from loyalty.reversals import (
    ReversedOrderPoints,
    describe_taken_back_points,
)
from tenant.credentials import tenant_site_name


@dataclass(frozen=True, slots=True)
class PaymentAfterCancel:
    """A confirmed payment that arrived for an order already closed: canceled,
    or returned with its payment never collected."""

    order_id: int
    payment_id: str
    payment_method: str
    #: Cash a courier collected: the customer may have kept the goods.
    by_courier: bool


@dataclass(frozen=True, slots=True)
class PaymentWithoutOrder:
    """A confirmed payment no order of the store accounts for."""

    payment_id: str
    provider: str
    amount: object


@dataclass(frozen=True, slots=True)
class PaymentMismatch:
    """A confirmed charge whose amount is not the order's."""

    order_id: int
    payment_id: str
    provider: str
    observed: object
    expected: object


@dataclass(frozen=True, slots=True)
class Overcharged:
    """A customer who paid an order more than once: the ledger holds more
    than the order is for. *given_back* is set when it is a courier's cash,
    and everything paid before, this much, had gone back to them: if they kept
    the goods, it pays for those and staff put the sale back
    (``order.lifecycle.kept_goods``)."""

    order_id: int
    payment_id: str
    provider: str
    excess: object
    given_back: object | None = None


@dataclass(frozen=True, slots=True)
class RefundFailed:
    """A refund the provider accepted and later failed."""

    order_id: int
    provider: str
    refund_id: str
    amount: object
    reason: str
    points_taken_back: ReversedOrderPoints


def _payment_after_cancel(
    alert: PaymentAfterCancel, env: RenderEnv
) -> dict[str, Any]:
    return {
        "site": tenant_site_name(),
        "order_id": alert.order_id,
        "payment_id": alert.payment_id,
        "provider": alert.payment_method,
        "by_courier": alert.by_courier,
    }


def _payment_without_order(
    alert: PaymentWithoutOrder, env: RenderEnv
) -> dict[str, Any]:
    return {
        "site": tenant_site_name(),
        "payment_id": alert.payment_id,
        "provider": alert.provider,
        "amount": alert.amount,
    }


def _payment_mismatch(alert: PaymentMismatch, env: RenderEnv) -> dict[str, Any]:
    return {
        "site": tenant_site_name(),
        "order_id": alert.order_id,
        "payment_id": alert.payment_id,
        "provider": alert.provider,
        "observed": alert.observed,
        "expected": alert.expected,
    }


def _overcharged(alert: Overcharged, env: RenderEnv) -> dict[str, Any]:
    return {
        "site": tenant_site_name(),
        "order_id": alert.order_id,
        "payment_id": alert.payment_id,
        "provider": alert.provider,
        "excess": alert.excess,
        "given_back": alert.given_back,
    }


def _refund_failed(alert: RefundFailed, env: RenderEnv) -> dict[str, Any]:
    return {
        "site": tenant_site_name(),
        "order_id": alert.order_id,
        "provider": alert.provider,
        "refund_id": alert.refund_id,
        "amount": alert.amount,
        "reason": alert.reason,
        "points_taken_back_note": describe_taken_back_points(
            alert.points_taken_back
        ),
    }


OPS_TEMPLATE_DIR = "emails/ops"

staff_email(
    "ops.payment_after_cancel",
    area="ops",
    title=_("Payment received for a closed order"),
    description=_(
        "Tells the store's staff that a payment arrived for an order that "
        "had already closed: it goes back to the customer, unless a courier "
        "collected it and the customer kept the goods."
    ),
    templates=f"{OPS_TEMPLATE_DIR}/payment_after_cancel",
    subject=gettext_noop(
        "[{site}] Payment received for closed order {order_id}"
    ),
    build_context=_payment_after_cancel,
    sample=lambda env: PaymentAfterCancel(
        order_id=1234,
        payment_id="pi_3QxExample",
        payment_method="stripe",
        by_courier=False,
    ),
)
staff_email(
    "ops.payment_without_order",
    area="ops",
    title=_("Payment that no order accounts for"),
    description=_(
        "Tells the store's staff that a confirmed payment has no order "
        "behind it, so the customer must be refunded or the order found."
    ),
    templates=f"{OPS_TEMPLATE_DIR}/payment_without_order",
    subject=gettext_noop("[{site}] Payment {payment_id} has no order"),
    build_context=_payment_without_order,
    sample=lambda env: PaymentWithoutOrder(
        payment_id="pi_3QxExample",
        provider="Stripe",
        amount=Money(Decimal("45.50"), "EUR"),
    ),
)
staff_email(
    "ops.payment_mismatch",
    area="ops",
    title=_("Payment that does not match its order"),
    description=_(
        "Tells the store's staff that a confirmed payment collected a "
        "different amount than its order is for."
    ),
    templates=f"{OPS_TEMPLATE_DIR}/payment_mismatch",
    subject=gettext_noop("[{site}] Payment does not match order {order_id}"),
    build_context=_payment_mismatch,
    sample=lambda env: PaymentMismatch(
        order_id=1234,
        payment_id="pi_3QxExample",
        provider="Stripe",
        observed=Money(Decimal("40.00"), "EUR"),
        expected=Money(Decimal("45.50"), "EUR"),
    ),
)
staff_email(
    "ops.overcharged",
    area="ops",
    title=_("Customer charged more than the order is for"),
    description=_(
        "Tells the store's staff that an order was paid more than once: the "
        "extra payment goes back to the customer, unless a courier collected "
        "it after the rest had gone back and the customer kept the goods."
    ),
    templates=f"{OPS_TEMPLATE_DIR}/overcharged",
    subject=gettext_noop("[{site}] Order {order_id} was paid more than once"),
    build_context=_overcharged,
    sample=lambda env: Overcharged(
        order_id=1234,
        payment_id="pi_3QxExample",
        provider="stripe",
        excess=Money(Decimal("45.50"), "EUR"),
    ),
)
staff_email(
    "ops.refund_failed",
    area="ops",
    title=_("A refund the provider accepted failed"),
    description=_(
        "Tells the store's staff that a refund failed after the provider "
        "accepted it, so the customer has not been paid back."
    ),
    templates=f"{OPS_TEMPLATE_DIR}/refund_failed",
    subject=gettext_noop("[{site}] Refund failed for order {order_id}"),
    build_context=_refund_failed,
    sample=lambda env: RefundFailed(
        order_id=1234,
        provider="Stripe",
        refund_id="re_3QxExample",
        amount=Money(Decimal("45.50"), "EUR"),
        reason="expired_or_canceled_card",
        points_taken_back=ReversedOrderPoints(order_points=45),
    ),
)
