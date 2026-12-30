"""``book_collected_cash``: the cash the releases before #1481 left out, and
what they had on the ledger already."""

from __future__ import annotations

import importlib
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.utils import timezone

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.factories.payment_transaction import PaymentTransactionFactory
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.payments.ledger_entries import LedgerEntries
from order.payments.offline_settlement import OfflineSettlementService
from shipping.interfaces import registered_providers
from shipping.locks import lock_order_and_shipments
from shipping.management.commands import book_collected_cash
from shipping.querysets import DEMO_SEED_KEY
from shipping_acs.attention import unattributed_payouts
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
from tests.utils.staff import store_tenant
from tests.utils.voucher_states import add_shipment

pytestmark = pytest.mark.django_db

NAMING = "0145_collections_named_by_their_parcel"
naming = importlib.import_module(f"order.migrations.{NAMING}")
OWED_BACK = "owed back, the order had closed unpaid"
PAYS = "pays the order"
ANOTHERS = "NOT booked, the ledger has it for another order"
SECOND = "a second payment, another collection paid it"


def _run(*args: str) -> tuple[list[str], str]:
    """The orders it names, and what it says of the store."""
    said = StringIO()
    try:
        call_command(
            "book_collected_cash",
            "--all-tenants",
            *args,
            stdout=said,
            stderr=said,
        )
    except CommandError as failed:
        said.write(str(failed))
    lines = said.getvalue().splitlines()
    return (
        [line for line in lines if line.startswith("  order ")],
        next(line for line in lines if " collection(s) " in line).split(": ")[
            1
        ],
    )


def _to_book(found: int) -> str:
    return f"{found} collection(s) to book (dry run)."


def _booked(found: int) -> str:
    return f"{found} collection(s) booked."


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
        f"{parcel.number} ({parcel.code}), 20.00 EUR: {outcome}"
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
    lines = [_line(parcel, status, payment, outcome)]

    assert _run() == (lines, _to_book(1))
    assert cash_collections(parcel) == []

    assert _run("--apply") == (lines, _booked(1))
    assert standing_of(parcel) == stands
    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
    assert len(staff_alerts()) == int(payment == UNPAID)
    assert customer_heard_nothing()
    assert _run("--apply") == ([], _booked(0))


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
    lines = [_line(parcel, COMPLETED, PAID, SECOND)]

    assert _run() == (lines, _to_book(1))
    assert _run("--apply") == (lines, _booked(1))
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

    assert _run() == ([], _to_book(0))


def _with_both_couriers(parcel_of, monkeypatch, status, payment):
    """An order each courier delivered a parcel of for cash."""
    acs = _proven(parcel_of("acs", status, payment=payment))
    add_shipment(acs.order, "boxnow", "live")
    boxnow = Parcel("boxnow", acs.order, monkeypatch)
    BoxNowShipment.objects.filter(pk=boxnow.row.pk).update(
        payment_mode="cod", amount_to_be_collected=AMOUNT
    )
    return {"acs": acs, "boxnow": _proven(boxnow)}


#: The couriers in the order the command asks them.
ASKED = [carrier.code for carrier in registered_providers()]
FIRST, THEN = sorted(CARRIERS, key=ASKED.index)


@pytest.mark.parametrize(
    ("status", "payment", "outcomes"),
    [
        (DELIVERED, PENDING, (PAYS, SECOND)),
        (RETURNED, UNPAID, (OWED_BACK, OWED_BACK)),
    ],
)
def test_the_dry_run_counts_what_the_line_before_settles(
    parcel_of, staff_alerts, monkeypatch, status, payment, outcomes
):
    parcels = _with_both_couriers(parcel_of, monkeypatch, status, payment)
    lines = [
        _line(parcels[carrier], status, payment, outcome)
        for carrier, outcome in zip((FIRST, THEN), outcomes, strict=True)
    ]

    assert _run() == (lines, _to_book(2))
    assert _run("--apply") == (lines, _booked(2))
    assert cash_collections(parcels[FIRST]) == [
        (parcels[FIRST].number, AMOUNT),
        (parcels[THEN].number, AMOUNT),
    ]


def test_an_error_undoes_the_whole_order(parcel_of, monkeypatch):
    parcels = _with_both_couriers(parcel_of, monkeypatch, DELIVERED, PENDING)
    works = book_collected_cash.record_collected_cash

    def fails_on_the_second(shipment, cash, **kwargs):
        if cash.reference == parcels[THEN].number:
            raise RuntimeError("no such luck")
        return works(shipment, cash, **kwargs)

    monkeypatch.setattr(
        book_collected_cash, "record_collected_cash", fails_on_the_second
    )

    assert _run("--apply") == (
        [f"  order {parcels[FIRST].order.pk}: no such luck"],
        _booked(0),
    )
    assert standing_of(parcels[FIRST]) == (DELIVERED, PENDING)
    assert cash_collections(parcels[FIRST]) == []


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize("apply", [(), ("--apply",)])
def test_cash_of_another_order_fails(parcel_of, carrier, apply):
    """The ledger has the number on an order from before; a later order is
    booked all the same."""
    parcel = _proven(parcel_of(carrier, DELIVERED, follows=None))
    kept = _proven(parcel_of(carrier, DELIVERED, follows=None))
    owner = PaymentTransactionFactory(
        kind=PaymentTransactionKind.COD_COLLECTION,
        provider=f"{carrier}_cod",
        provider_reference=parcel.number,
        amount=AMOUNT,
    )

    lines, total = _run(*apply)

    assert lines == [
        _line(parcel, DELIVERED, PENDING, ANOTHERS),
        _line(kept, DELIVERED, PENDING, PAYS),
    ]
    assert total == (_booked(1) if apply else _to_book(1))
    waits_for_staff = carrier == "acs" and bool(apply)
    assert [payout.voucher_no for payout in unattributed_payouts()] == (
        [parcel.number] if waits_for_staff else []
    )
    if waits_for_staff:
        # With the payouts no shipment explains, so the next run is clean.
        assert _run(*apply) == ([], _booked(0))
    else:
        with pytest.raises(
            CommandError, match=f"NOT booked: .*{parcel.number}"
        ):
            call_command("book_collected_cash", "--all-tenants", *apply)
    assert standing_of(parcel) == (DELIVERED, PENDING)
    assert cash_collections(parcel) == []
    owner.refresh_from_db()
    assert owner.order_id != parcel.order.pk


@pytest.mark.parametrize("refused", CARRIERS)
def test_a_refused_parcel_holds_no_other_of_its_order(
    parcel_of, monkeypatch, refused
):
    """The answer is about that parcel: the other one's cash is this order's
    all the same, as its courier's own report would book it."""
    parcels = _with_both_couriers(parcel_of, monkeypatch, DELIVERED, PENDING)
    PaymentTransactionFactory(
        kind=PaymentTransactionKind.COD_COLLECTION,
        provider=f"{refused}_cod",
        provider_reference=parcels[refused].number,
        amount=AMOUNT,
    )
    (booked,) = set(CARRIERS) - {refused}
    lines = [
        _line(
            parcels[carrier],
            DELIVERED,
            PENDING,
            ANOTHERS if carrier == refused else PAYS,
        )
        for carrier in (FIRST, THEN)
    ]

    assert _run() == (lines, _to_book(1))
    assert _run("--apply") == (lines, _booked(1))
    assert standing_of(parcels[booked]) == (COMPLETED, PAID)
    assert cash_collections(parcels[booked]) == [
        (parcels[booked].number, AMOUNT)
    ]


@pytest.mark.parametrize("fails", ["ledger", "after"])
def test_one_that_fails_is_undone_and_keeps_no_other_from_it(
    parcel_of, monkeypatch, fails
):
    """*fails*: once its collection is on the ledger, or once it is paid too."""
    failing, other = (
        _proven(parcel_of("acs", DELIVERED, follows=None)) for _ in range(2)
    )
    owner, name = {
        "ledger": (LedgerEntries, "mark_paid"),
        "after": (OrderLifecycleService, "maybe_advance_to_completed"),
    }[fails]
    works = getattr(owner, name)
    booked_then = []

    def step(order, **kwargs):
        if order.pk == failing.order.pk:
            booked_then.append(cash_collections(failing))
            raise RuntimeError("no such luck")
        return works(order, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(owner, name, step)
        lines, total = _run("--apply")

    assert booked_then == [[(failing.number, AMOUNT)]]
    assert lines == [
        f"  order {failing.order.pk}: no such luck",
        _line(other, DELIVERED, PENDING, PAYS),
    ]
    assert total == _booked(1)
    assert standing_of(failing) == (DELIVERED, PENDING)
    assert cash_collections(failing) == []
    assert cash_collections(other) == [(other.number, AMOUNT)]

    assert _run("--apply") == (
        [_line(failing, DELIVERED, PENDING, PAYS)],
        _booked(1),
    )
    assert cash_collections(failing) == [(failing.number, AMOUNT)]


def test_a_failure_in_one_store_keeps_no_other_from_its_turn(monkeypatch):
    first, second = store_tenant("cash_first"), store_tenant("cash_second")
    turns = []

    def fails(command, *, apply_changes):
        turns.append(connection.schema_name)
        command._fail("order 1: no such luck")

    monkeypatch.setattr(
        book_collected_cash.Command, "_handle_for_schema", fails
    )

    with pytest.raises(CommandError) as failed:
        call_command("book_collected_cash", "--all-tenants", stderr=StringIO())

    for store in (first, second):
        assert store.schema_name in turns
        assert f"{store.schema_name}/order 1: no such luck" in str(failed.value)


def _another_parcel(parcel: Parcel) -> None:
    """Staff had the courier's voucher replaced: another number, unproven."""
    if parcel.code == "acs":
        AcsShipment.objects.filter(pk=parcel.row.pk).update(
            voucher_no="7000009999"
        )
    else:
        BoxNowShipment.objects.filter(pk=parcel.row.pk).update(
            parcel_id="9219709999", parcel_state="new"
        )


def _no_proof(parcel: Parcel) -> None:
    if parcel.code == "acs":
        AcsCodPayout.objects.update(shipment=None)
    else:
        BoxNowShipment.objects.update(parcel_state="new")


def _booked_by_its_courier(parcel: Parcel) -> None:
    OfflineSettlementService.settle_cod_payment(
        parcel.order,
        amount=AMOUNT,
        provider=f"{parcel.code}_cod",
        reference=parcel.number,
    )


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize("apply", [(), ("--apply",)])
@pytest.mark.parametrize(
    ("change", "on_the_ledger"),
    [(_another_parcel, 0), (_no_proof, 0), (_booked_by_its_courier, 1)],
)
def test_what_changes_before_the_lock_counts(
    parcel_of, monkeypatch, carrier, apply, change, on_the_ledger
):
    parcel = _proven(parcel_of(carrier, DELIVERED, follows=None))

    def changed_meanwhile(order_id):
        change(parcel)
        lock_order_and_shipments(order_id)

    monkeypatch.setattr(
        book_collected_cash, "lock_order_and_shipments", changed_meanwhile
    )

    assert _run(*apply) == ([], _booked(0) if apply else _to_book(0))
    assert cash_collections(parcel) == [(parcel.number, AMOUNT)] * on_the_ledger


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

        assert _run() == ([], _to_book(0))
        assert _run("--apply") == ([], _booked(0))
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

        lines = [_line(parcel, RETURNED, UNPAID, OWED_BACK)]
        assert _run("--apply") == (lines, _booked(1))
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert len(staff_alerts()) == 1
