"""Cash a courier collected for an order that was paid another way before
(#1555): by card, given back or not, or by bank transfer. Row 13a of the table
in ``docs/order/replaced-parcel.md``.
"""

from __future__ import annotations

import pytest
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.factories import PaymentTransactionFactory
from order.factories.item import OrderItemFactory
from order.models import CreditAllocation
from order.models.order import Order
from order.payments.overcharge import Overcharge
from order.payments.payment_ledger import PaymentLedger
from order.refunds.service import RefundService
from product.factories.product import ProductFactory
from shipping.services import ShippingService
from tests.integration.shipping.support import (
    AMOUNT,
    CARRIERS,
    COMPLETED,
    PAID,
    Parcel,
    cash_collections,
    standing_of,
)
from tests.integration.shipping.test_book_collected_cash import (
    SECOND,
    _booked,
    _line,
    _proven,
    _run,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db

REFUNDED = PaymentStatus.REFUNDED
PARTLY = PaymentStatus.PARTIALLY_REFUNDED
CARD = ("stripe", PaymentTransactionKind.CHARGE)
BANK = ("bank_transfer", PaymentTransactionKind.OFFLINE_COLLECTION)


def _eur(amount: str) -> Money:
    return Money(amount, "EUR")


def _order_of(parcel: Parcel) -> Order:
    return Order.objects.get(pk=parcel.order.pk)


def _paid_before(
    parcel: Parcel,
    how: tuple[str, PaymentTransactionKind] = CARD,
    *,
    paid: str = "20.00",
    back: str | None = None,
) -> Parcel:
    """The order of *parcel*, for one product of 20 euros, was paid *paid* before its cash was collected, and
    *back* of it was given back."""
    provider, kind = how
    OrderItemFactory(
        order=parcel.order,
        product=ProductFactory(vat=VatFactory(value=24)),
        price=AMOUNT,
        quantity=1,
    )
    Order.objects.filter(pk=parcel.order.pk).update(
        shipping_price=_eur("0.00"), amount_due=AMOUNT
    )
    PaymentTransactionFactory(
        order=parcel.order,
        kind=kind,
        provider=provider,
        provider_reference=f"first-{parcel.order.pk}",
        amount=_eur(paid),
    )
    if back:
        with FakeStripeRefunds():
            RefundService.refund_order(_order_of(parcel), amount=_eur(back))
    return parcel


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize(
    ("how", "paid", "back", "stands", "too_much"),
    [
        pytest.param(CARD, "20.00", "20.00", REFUNDED, "20.00", id="all back"),
        pytest.param(
            CARD, "12.00", "12.00", REFUNDED, "12.00", id="a part paid, back"
        ),
        pytest.param(CARD, "20.00", "5.00", PARTLY, "20.00", id="a part back"),
        pytest.param(CARD, "20.00", None, PAID, "20.00", id="none back"),
        pytest.param(BANK, "20.00", None, PAID, "20.00", id="bank transfer"),
    ],
)
def test_it_is_booked_once_as_a_second_payment(
    parcel_of, paid_orders, carrier, how, paid, back, stands, too_much
):
    parcel = _paid_before(
        parcel_of(carrier, COMPLETED, follows=None, payment=PAID),
        how,
        paid=paid,
        back=back,
    )
    assert standing_of(parcel) == (COMPLETED, stands)

    parcel.pays_out()
    parcel.pays_out()

    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
    assert standing_of(parcel) == (COMPLETED, stands)
    order = _order_of(parcel)
    assert order.overcharged_at is not None
    assert Overcharge.excess_held(order) == _eur(too_much).amount
    assert paid_orders() == []


@pytest.mark.parametrize("carrier", CARRIERS)
def test_it_can_be_given_back_and_credits_nothing_again(parcel_of, carrier):
    parcel = _paid_before(
        parcel_of(carrier, COMPLETED, follows=None, payment=PAID), back="20.00"
    )
    parcel.pays_out()
    assert PaymentLedger.refundable(_order_of(parcel)) == AMOUNT.amount

    result = RefundService.refund_order(
        _order_of(parcel), repayment_reference="TRX-1"
    )

    assert (result.complete, result.refunded) == (True, AMOUNT)
    order = _order_of(parcel)
    assert PaymentLedger.refundable(order) == 0
    assert order.overcharged_at is None
    assert order.payment_status == REFUNDED
    assert list(
        CreditAllocation.objects.filter(order=order)
        .order_by("pk")
        .values_list("goods_claimed", flat=True)
    ) == [AMOUNT.amount, 0]


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize("back", ["20.00", None])
def test_the_list_of_cash_to_book_has_it_until_it_is(parcel_of, carrier, back):
    parcel = _proven(
        _paid_before(
            parcel_of(carrier, COMPLETED, follows=None, payment=PAID), back=back
        )
    )
    to_book = ShippingService.carrier_of(parcel.row).unbooked_collections
    assert list(to_book()) == [parcel.row]

    stands = REFUNDED if back else PAID
    assert _run("--apply") == (
        [_line(parcel, COMPLETED, stands, SECOND)],
        _booked(1),
    )

    assert list(to_book()) == []
    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
