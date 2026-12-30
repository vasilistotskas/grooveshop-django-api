"""``0145_collections_named_by_their_parcel`` gives the cash collected before
the ledger the number its courier proves it by.

The old rows are written by ``0067`` itself, and each migration runs on the
registry it receives, so its dependencies are tested too.
"""

from __future__ import annotations

import importlib

import pytest
from django.db import IntegrityError, transaction
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.payment_transaction import PaymentTransactionFactory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.refunds.service import RefundService
from shipping_acs.models import AcsShipment
from shipping_boxnow.models import BoxNowShipment
from tests.utils.ledger_backfill import (
    add_paid_amount_columns,
    historical_apps,
    paid_before_the_ledger,
    run_backfill,
)
from tests.utils.voucher_states import add_shipment, order_with_voucher

pytestmark = pytest.mark.django_db

NAME = "0145_collections_named_by_their_parcel"
AMOUNT = Money(20, "EUR")
CARRIERS = ["acs", "boxnow"]
migration = importlib.import_module(f"order.migrations.{NAME}")


@pytest.fixture(autouse=True)
def _columns_of_0067(db):
    add_paid_amount_columns()


def _run() -> None:
    migration.name_collections_by_their_parcel(historical_apps(NAME), None)


def _old_order(carrier: str, voucher: str | None = "live") -> Order:
    """An order whose cash *carrier* had collected before the ledger."""
    order = order_with_voucher(
        carrier,
        voucher,
        status=OrderStatus.COMPLETED,
        payment_status=PaymentStatus.COMPLETED,
        payment_method=f"{carrier}_cod",
        shipping_price=AMOUNT,
    )
    paid_before_the_ledger(order, AMOUNT.amount)
    return order


def _number(order: Order, carrier: str) -> str:
    if carrier == "acs":
        voucher_no = AcsShipment.objects.get(order=order).voucher_no
        assert voucher_no is not None
        return voucher_no
    parcel_id = BoxNowShipment.objects.get(order=order).parcel_id
    assert parcel_id is not None
    return parcel_id


def _references(order: Order) -> list[tuple[str, str]]:
    return list(
        PaymentTransaction.objects.filter(order=order)
        .order_by("pk")
        .values_list("provider", "provider_reference")
    )


@pytest.mark.parametrize("carrier", CARRIERS)
def test_the_row_gets_the_number_of_its_parcel(carrier):
    order, other = _old_order(carrier), _old_order(carrier)
    run_backfill()
    assert _references(order) == [(f"{carrier}_cod", f"order-{order.pk}")]

    _run()

    named = [(f"{carrier}_cod", _number(order, carrier))]
    assert _references(order) == named
    assert _references(other) == [(f"{carrier}_cod", _number(other, carrier))]

    _run()

    assert _references(order) == named


@pytest.mark.parametrize("carrier", CARRIERS)
def test_with_a_shipment_of_each_courier_it_is_its_own(carrier):
    order = _old_order(carrier)
    (other,) = set(CARRIERS) - {carrier}
    add_shipment(order, other, "live")
    run_backfill()

    _run()

    assert _references(order) == [(f"{carrier}_cod", _number(order, carrier))]


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize("nothing", [None, ""])
def test_with_no_number_to_take_it_stays(carrier, nothing):
    """A shipment that never got one, and one of the other courier alone."""
    unnamed = _old_order(carrier, voucher=None)
    shipment = getattr(unnamed, f"{carrier}_shipment")
    number = {"acs": "voucher_no", "boxnow": "parcel_id"}[carrier]
    type(shipment).objects.filter(pk=shipment.pk).update(**{number: nothing})
    (other,) = set(CARRIERS) - {carrier}
    elsewhere = _old_order(other)
    Order.objects.filter(pk=elsewhere.pk).update(
        payment_method=f"{carrier}_cod"
    )
    run_backfill()

    _run()

    for order in (unnamed, elsewhere):
        assert _references(order) == [(f"{carrier}_cod", f"order-{order.pk}")]


def test_other_rows_are_not_touched():
    """Only 0067's name for the cash of the row's own order."""
    order = _old_order("acs")
    for provider, reference, kind in (
        ("acs_cod", "9900000001", PaymentTransactionKind.COD_COLLECTION),
        (
            "acs_cod",
            f"order-{order.pk + 1}",
            PaymentTransactionKind.COD_COLLECTION,
        ),
        (
            "offline",
            f"order-{order.pk}",
            PaymentTransactionKind.OFFLINE_COLLECTION,
        ),
        ("acs_cod", f"order-{order.pk}", PaymentTransactionKind.CHARGE),
    ):
        PaymentTransactionFactory(
            order=order,
            provider=provider,
            provider_reference=reference,
            kind=kind,
            amount=AMOUNT,
        )
    before = _references(order)

    _run()

    assert _references(order) == before


def test_what_was_refunded_of_it_stays_refunded():
    order = _old_order("acs")
    run_backfill()
    refunded = RefundService.refund_order(
        order, amount=Money(5, "EUR"), repayment_reference="TRANSFER-1"
    )
    assert refunded.complete

    _run()

    collection = order.payment_transactions.get(
        kind=PaymentTransactionKind.COD_COLLECTION
    )
    refund = order.payment_transactions.get(kind=PaymentTransactionKind.REFUND)
    assert collection.provider_reference == _number(order, "acs")
    assert (refund.charge, refund.amount) == (collection, Money(5, "EUR"))


def test_the_same_cash_twice_on_the_ledger_is_refused():
    order, fine = _old_order("acs"), _old_order("acs")
    run_backfill()
    PaymentTransactionFactory(
        order=order,
        provider="acs_cod",
        provider_reference=_number(order, "acs"),
        kind=PaymentTransactionKind.COD_COLLECTION,
        amount=AMOUNT,
    )

    with (
        pytest.raises(
            IntegrityError, match="unique_payment_transaction_reference"
        ),
        transaction.atomic(),
    ):
        _run()

    assert _references(fine) == [("acs_cod", f"order-{fine.pk}")]
