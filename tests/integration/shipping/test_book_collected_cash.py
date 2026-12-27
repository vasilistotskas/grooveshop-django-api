"""``book_collected_cash``: the cash the releases before #1481 left out, and
what they had on the ledger already."""

from __future__ import annotations

import importlib
from contextlib import nullcontext
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.factories.payment_transaction import PaymentTransactionFactory
from order.models.order import Order
from order.payments.offline_settlement import OfflineSettlementService
from shipping.locks import lock_with_order
from shipping.management.commands import book_collected_cash
from shipping.parcel_reports import record_collected_cash
from shipping.querysets import DEMO_SEED_KEY
from shipping_acs.models import AcsCodPayout, AcsShipment
from shipping_boxnow.models import BoxNowShipment
from tests.integration.shipping.support import (
    AMOUNT,
    CARRIERS,
    COMPLETED,
    DELIVERED,
    PAID,
    PENDING,
    RETURNED,
    UNPAID,
    Parcel,
    cash_collections,
    customer_heard_nothing,
    standing_of,
)
from tests.utils.ledger_backfill import (
    add_paid_amount_columns,
    historical_apps,
    paid_before_the_ledger,
    run_backfill,
)

pytestmark = pytest.mark.django_db

NAMING = "0145_collections_named_by_their_parcel"
naming = importlib.import_module(f"order.migrations.{NAMING}")
OWED_BACK = "owed back, the order had closed unpaid"
PAYS = "pays the order"
SECOND = "a second payment, another collection paid it"


def _run(*args: str) -> str:
    said = StringIO()
    call_command(
        "book_collected_cash", "--all-tenants", *args, stdout=said, stderr=said
    )
    return said.getvalue()


def _proven(parcel: Parcel) -> Parcel:
    """The courier's proof is on the shipment, and nothing booked."""
    if parcel.code == "boxnow":
        BoxNowShipment.objects.filter(pk=parcel.row.pk).update(
            parcel_state="delivered"
        )
        return parcel
    AcsCodPayout.objects.create(
        shipment=parcel.row,
        voucher_no=parcel.number,
        cod_payment_date=timezone.localdate(),
        cod_amount_total=AMOUNT,
    )
    return parcel


def _line(parcel: Parcel, status: str, payment: str, outcome: str) -> str:
    return (
        f"  order {parcel.order.pk}: {status}, payment {payment}, parcel "
        f"{parcel.number} ({parcel.code}), 20.00 EUR: {outcome}\n"
    )


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize(
    ("status", "payment", "outcome", "stands"),
    [
        (RETURNED, UNPAID, OWED_BACK, (RETURNED, UNPAID)),
        (DELIVERED, PENDING, PAYS, (COMPLETED, PAID)),
    ],
)
def test_it_is_listed_then_booked_once(
    parcel_of, staff_alerts, carrier, status, payment, outcome, stands
):
    parcel = _proven(parcel_of(carrier, status, payment=payment, follows=None))
    line = _line(parcel, status, payment, outcome)

    listed = _run()

    assert line in listed
    assert "1 collection(s) to book (dry run)." in listed
    assert cash_collections(parcel) == []

    booked = _run("--apply")

    assert line in booked
    assert "1 collection(s) booked." in booked
    assert standing_of(parcel) == stands
    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
    assert len(staff_alerts()) == int(payment == UNPAID)
    assert customer_heard_nothing()
    assert "0 collection(s) booked." in _run("--apply")


@pytest.mark.parametrize("carrier", CARRIERS)
def test_a_second_payment_is_called_one(parcel_of, carrier):
    parcel = _proven(parcel_of(carrier, COMPLETED, payment=PAID))
    PaymentTransactionFactory(
        order=parcel.order,
        kind=PaymentTransactionKind.COD_COLLECTION,
        provider=f"{carrier}_cod",
        provider_reference="9900000009",
        amount=AMOUNT,
    )
    line = _line(parcel, COMPLETED, PAID, SECOND)

    assert line in _run()
    assert line in _run("--apply")
    assert cash_collections(parcel) == [
        ("9900000009", AMOUNT),
        (parcel.number, AMOUNT),
    ]
    assert Order.objects.get(pk=parcel.order.pk).overcharged_at is not None


def test_acs_cash_received_another_way(parcel_of):
    parcel = parcel_of("acs", RETURNED, payment=UNPAID)
    AcsShipment.objects.update(cod_received_outside_acs_at=timezone.now())

    _run("--apply")

    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]


@pytest.mark.parametrize("carrier", CARRIERS)
def test_what_is_right_is_left_alone(parcel_of, carrier):
    """An order paid with no collection on its ledger, one with no proof, one
    with no cash, and a parcel the demo store made up."""
    _proven(parcel_of(carrier, COMPLETED, payment=PAID))
    parcel_of(carrier, DELIVERED)
    _proven(parcel_of(carrier, RETURNED, cash=False, payment=UNPAID))
    demo = _proven(parcel_of(carrier, DELIVERED))
    type(demo.row).objects.filter(pk=demo.row.pk).update(
        metadata={DEMO_SEED_KEY: True}
    )

    assert "0 collection(s) to book (dry run)." in _run()


@pytest.mark.parametrize("carrier", CARRIERS)
def test_a_deleted_order_is_named_and_stops_nothing(parcel_of, carrier):
    deleted = _proven(parcel_of(carrier, DELIVERED, follows=None))
    deleted.order.delete()
    kept = _proven(parcel_of(carrier, DELIVERED, follows=None))
    named = _line(
        deleted, DELIVERED, PENDING, "left alone, the order is deleted"
    )

    listed = _run()

    assert named in listed
    assert "1 collection(s) to book (dry run)." in listed

    booked = _run("--apply")

    assert named in booked
    assert "1 collection(s) booked." in booked
    assert cash_collections(deleted) == []
    assert cash_collections(kept) == [(kept.number, AMOUNT)]


def test_one_that_fails_keeps_no_other_from_it(parcel_of, monkeypatch):
    """Neither a later order of its store nor the stores after it, and the run
    ends as failed. The second store is the same one again, where the booking
    that failed works."""
    failing, other = (
        _proven(parcel_of("acs", DELIVERED, follows=None)) for _ in range(2)
    )
    answers = iter([RuntimeError("no such luck")])

    def booking(*args, **kwargs):
        if error := next(answers, None):
            raise error
        return record_collected_cash(*args, **kwargs)

    monkeypatch.setattr(book_collected_cash, "record_collected_cash", booking)
    monkeypatch.setattr(
        book_collected_cash.Command,
        "iter_tenant_contexts",
        lambda *_args: [nullcontext(), nullcontext()],
    )
    said = StringIO()

    with pytest.raises(CommandError) as failed:
        call_command("book_collected_cash", "--apply", stdout=said, stderr=said)

    assert str(failed.value).startswith("NOT booked: ")
    assert str(failed.value).endswith(
        f"/order {failing.order.pk}: no such luck"
    )
    assert (
        _line(failing, DELIVERED, PENDING, "failed: no such luck")
        in said.getvalue()
    )
    assert said.getvalue().count(": 1 collection(s) booked.") == 2
    for parcel in (failing, other):
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]


def test_one_its_courier_books_meanwhile_is_not_counted(parcel_of, monkeypatch):
    parcel = _proven(parcel_of("acs", DELIVERED, follows=None))

    def after_the_payout_run(shipments):
        OfflineSettlementService.settle_cod_payment(
            parcel.order,
            amount=AMOUNT,
            provider="acs_cod",
            reference=parcel.number,
        )
        return lock_with_order(shipments)

    monkeypatch.setattr(
        book_collected_cash, "lock_with_order", after_the_payout_run
    )

    said = _run("--apply")

    assert (
        _line(parcel, DELIVERED, PENDING, "booked meanwhile, nothing to do")
        in said
    )
    assert "0 collection(s) booked." in said
    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]


class TestAnOrderFromBeforeTheLedger:
    """Its row was written by ``0067`` and named by ``0145``: the proof of
    that very cash is no second payment, whoever brings it."""

    @pytest.fixture
    def old(self, parcel_of):
        add_paid_amount_columns()

        def make(carrier: str, status: str, payment: str) -> Parcel:
            parcel = parcel_of(carrier, status, payment=payment, follows=None)
            Order.objects.filter(pk=parcel.order.pk).update(
                payment_method=f"{carrier}_cod"
            )
            paid_before_the_ledger(parcel.order, AMOUNT.amount)
            run_backfill()
            naming.name_collections_by_their_parcel(
                historical_apps(NAMING), None
            )
            return parcel

        return make

    CASES = [
        (carrier, status, payment)
        for carrier in CARRIERS
        for status, payment in (
            (COMPLETED, PAID),
            (RETURNED, PAID),
            (COMPLETED, PaymentStatus.PARTIALLY_REFUNDED),
        )
    ]

    @pytest.mark.parametrize(("carrier", "status", "payment"), CASES)
    def test_the_command_finds_nothing(self, old, carrier, status, payment):
        parcel = _proven(old(carrier, status, payment))

        assert "0 collection(s) to book (dry run)." in _run()
        assert "0 collection(s) booked." in _run("--apply")
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]

    @pytest.mark.parametrize(("carrier", "status", "payment"), CASES)
    def test_the_couriers_own_report_changes_nothing(
        self, old, carrier, status, payment
    ):
        """``reconcile_acs_cod`` over days gone by, BOX NOW's event again."""
        parcel = old(carrier, status, payment)

        parcel.pays_out()

        assert standing_of(parcel) == (status, payment)
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert Order.objects.get(pk=parcel.order.pk).overcharged_at is None

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_one_that_closed_unpaid_is_owed_its_cash(
        self, old, staff_alerts, carrier
    ):
        """No payment, so 0067 gave it no row."""
        parcel = _proven(old(carrier, RETURNED, UNPAID))

        assert _line(parcel, RETURNED, UNPAID, OWED_BACK) in _run("--apply")
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert len(staff_alerts()) == 1
