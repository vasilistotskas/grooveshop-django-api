"""Cash a courier collected for an order that was paid another way before
(#1555): by card, given back or not, or by bank transfer. Row 13a of the table
in ``docs/order/replaced-parcel.md``.
"""

from __future__ import annotations

import pytest
from django.utils import translation
from djmoney.money import Money

from order.emails.ops import Overcharged
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.exceptions import PaymentError
from order.factories import PaymentTransactionFactory
from order.factories.item import OrderItemFactory
from order.models import CreditAllocation
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.ledger_entries import LedgerEntries
from order.payments.offline_settlement import OfflineSettlementService
from order.payments.overcharge import Overcharge
from order.payments.payment_ledger import PaymentLedger
from order.refunds.service import RefundService
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from shipping.services import ShippingService
from tests.integration.shipping.support import (
    AMOUNT,
    CARRIERS,
    COMPLETED,
    DELIVERED,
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


@pytest.fixture
def alerts(monkeypatch):
    """What the overcharge alert was told."""
    told: list[Overcharged] = []
    monkeypatch.setattr(
        "order.payments.overcharge.email_send.send_email",
        lambda _key, about: told.append(about),
    )
    return told


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize(
    ("how", "paid", "back", "stands", "too_much"),
    [
        pytest.param(CARD, "20.00", "20.00", REFUNDED, "20.00", id="all back"),
        pytest.param(CARD, "20.00", "5.00", PARTLY, "20.00", id="a part back"),
        pytest.param(CARD, "20.00", None, PAID, "20.00", id="none back"),
        pytest.param(BANK, "20.00", None, PAID, "20.00", id="bank transfer"),
    ],
)
def test_it_is_booked_once_as_a_second_payment(
    parcel_of, paid_orders, alerts, carrier, how, paid, back, stands, too_much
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
    [alert] = alerts
    all_back = stands == REFUNDED
    assert alert == Overcharged(
        order_id=order.pk,
        payment_id=parcel.number,
        provider=f"{carrier}_cod",
        excess=_eur(too_much),
        given_back=_eur(back) if all_back else None,
    )
    notes = OrderHistory.objects.filter(
        order=order, new_value__note__startswith=f"Payment {parcel.number} "
    ).values_list("new_value__note", flat=True)
    assert [("Ask before you refund it" in note) for note in notes] == [
        all_back
    ]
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
@pytest.mark.parametrize(
    ("how", "back"), [(CARD, "20.00"), (CARD, None), (BANK, None)]
)
def test_the_list_of_cash_to_book_has_it_until_it_is(
    parcel_of, carrier, how, back
):
    parcel = _proven(
        _paid_before(
            parcel_of(carrier, COMPLETED, follows=None, payment=PAID),
            how,
            back=back,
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


@pytest.mark.parametrize("carrier", CARRIERS)
def test_cash_pays_an_order_whose_card_was_declined(
    parcel_of, paid_orders, carrier
):
    """Staff sent it for cash instead: no money had come for it."""
    parcel = _proven(
        parcel_of(
            carrier, DELIVERED, follows=None, payment=PaymentStatus.FAILED
        )
    )
    to_book = ShippingService.carrier_of(parcel.row).unbooked_collections
    assert list(to_book()) == [parcel.row]

    parcel.pays_out()

    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
    assert standing_of(parcel) == (COMPLETED, PAID)
    assert paid_orders() == [parcel.order]
    assert _order_of(parcel).overcharged_at is None
    assert list(to_book()) == []


@pytest.mark.parametrize("carrier", CARRIERS)
def test_a_transfer_waits_while_the_couriers_cash_is_to_come(
    parcel_of, carrier
):
    """ACS pays the store by bank transfer: confirmed as the customer's own, its
    payout would be a second payment."""
    parcel = parcel_of(carrier, DELIVERED, follows=None)
    transfer = PayWayFactory(
        settlement=PaySettlement.OFFLINE_TRANSFER, provider_code=""
    )
    Order.objects.filter(pk=parcel.order.pk).update(
        pay_way=transfer, amount_due=AMOUNT
    )

    with (
        translation.override("en"),
        pytest.raises(
            PaymentError, match="collects cash for it and reports that"
        ),
    ):
        OfflineSettlementService.confirm_offline_payment(
            _order_of(parcel),
            amount=AMOUNT,
            reference="ACS-DEPOSIT",
            courier="",
            confirmed_by="staff@example.com",
        )
    assert not PaymentTransaction.objects.filter(order=parcel.order).exists()

    parcel.pays_out()

    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
    assert standing_of(parcel) == (COMPLETED, PAID)
    assert _order_of(parcel).overcharged_at is None


def test_all_had_gone_back_when_a_dispute_took_the_rest(parcel_of, alerts):
    parcel = _paid_before(
        parcel_of("acs", COMPLETED, follows=None, payment=PAID), back="5.00"
    )
    LedgerEntries.record_chargeback(
        _order_of(parcel),
        charge=PaymentTransaction.objects.get(
            order=parcel.order, kind=PaymentTransactionKind.CHARGE
        ),
        amount=_eur("15.00"),
        reference="dp_1",
    )
    alerts.clear()

    parcel.pays_out()

    assert [alert.given_back for alert in alerts] == [AMOUNT]


def test_a_second_card_payment_is_called_a_duplicate(parcel_of, alerts):
    """No parcel came with it, so it pays for no goods they kept."""
    parcel = _paid_before(
        parcel_of("acs", COMPLETED, follows=None, payment=PAID), back="20.00"
    )
    alerts.clear()

    LedgerEntries.record_charge(
        _order_of(parcel), amount=AMOUNT, provider="stripe", reference="again"
    )

    assert [(alert.excess, alert.given_back) for alert in alerts] == [
        (AMOUNT, None)
    ]
