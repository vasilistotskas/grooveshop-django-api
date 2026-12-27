"""A collection the ledger holds for another order pays no second one: every
path that books a courier's cash refuses it, and staff are told."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from django.utils.translation import gettext

from order.enum.payment_transaction import PaymentTransactionKind
from order.factories.payment_transaction import PaymentTransactionFactory
from order.models.payment_transaction import PaymentTransaction
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.signals import order_paid
from shipping.parcel_reports import CASH_OF_ANOTHER_ORDER
from shipping_acs.attention import unattributed_payouts
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import AcsCodSettlementError
from shipping_acs.models import AcsCodPayout, AcsShipment
from shipping_acs.services.cod import AcsCod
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
    note_texts,
    notes_of,
    standing_of,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def paid_orders():
    """The orders announced as paid."""
    announced = MagicMock()
    order_paid.connect(announced, weak=False)
    yield lambda: [call.kwargs["order"] for call in announced.call_args_list]
    order_paid.disconnect(announced)


def _on_another_order(parcel: Parcel) -> PaymentTransaction:
    """The cash of *parcel* is on the ledger of another order."""
    return PaymentTransactionFactory(
        kind=PaymentTransactionKind.COD_COLLECTION,
        provider=f"{parcel.code}_cod",
        provider_reference=parcel.number,
        amount=AMOUNT,
    )


def _settle(parcel: Parcel) -> CashSettlement:
    return OfflineSettlementService.settle_cod_payment(
        parcel.order,
        amount=AMOUNT,
        provider=f"{parcel.code}_cod",
        reference=parcel.number,
    )


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize("raced", [False, True])
@pytest.mark.parametrize(
    ("status", "payment"),
    [(DELIVERED, PENDING), (RETURNED, UNPAID)],
)
def test_it_is_refused(parcel_of, monkeypatch, carrier, raced, status, payment):
    """*raced*: the other order took the number after it was looked up."""
    parcel = parcel_of(carrier, status, payment=payment)
    if raced:
        monkeypatch.setattr(
            OfflineSettlementService,
            "collection_owner",
            staticmethod(lambda _cash: None),
        )
    theirs = _on_another_order(parcel)

    assert _settle(parcel) is CashSettlement.ANOTHER_ORDERS

    assert standing_of(parcel) == (status, payment)
    assert list(PaymentTransaction.objects.all()) == [theirs]


def test_the_same_number_of_the_other_courier_is_another_parcel(parcel_of):
    parcel = parcel_of("acs", DELIVERED)
    PaymentTransactionFactory(
        kind=PaymentTransactionKind.COD_COLLECTION,
        provider="boxnow_cod",
        provider_reference=parcel.number,
        amount=AMOUNT,
    )

    assert _settle(parcel) is CashSettlement.PAID
    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize(
    ("status", "payment"),
    [(DELIVERED, PENDING), (RETURNED, UNPAID), (COMPLETED, PAID)],
)
def test_the_couriers_proof_leaves_a_note_and_no_payment(
    parcel_of, staff_alerts, paid_orders, carrier, status, payment
):
    parcel = parcel_of(carrier, status, payment=payment, follows=None)
    theirs = _on_another_order(parcel)

    for _ in range(2):
        parcel.pays_out()

    assert standing_of(parcel) == (status, payment)
    assert cash_collections(parcel) == []
    assert notes_of(parcel) == note_texts(
        parcel, CASH_OF_ANOTHER_ORDER, other=theirs.order_id
    )
    assert staff_alerts() == []
    assert paid_orders() == []


def test_acs_paid_it_out_and_staff_find_the_payout(parcel_of, monkeypatch):
    """With the payouts no shipment explains; the others are booked."""
    parcel, fine = (parcel_of("acs", DELIVERED) for _ in range(2))
    _on_another_order(parcel)
    client = MagicMock()
    client.return_value.cod_beneficiary_info.return_value = [
        {
            "POD": each.number,
            "Parcel_COD_Amount": str(AMOUNT.amount),
            "COD_Payment_Date": "2026-12-27T00:00:00",
        }
        for each in (parcel, fine)
    ]
    monkeypatch.setattr("shipping_acs.client.AcsClient", client)

    counted = AcsCod.reconcile_cod_payouts(silent_for_customer=True)

    assert counted == {
        "upserted": 2,
        "linked": 1,
        "skipped": 0,
        "unmatched": 1,
        "rows": 2,
    }
    assert [p.voucher_no for p in unattributed_payouts()] == [parcel.number]
    assert AcsCodPayout.objects.get(voucher_no=fine.number).shipment == fine.row
    assert standing_of(fine) == (COMPLETED, PAID)


def test_acs_cash_received_another_way_is_refused(parcel_of):
    """Nothing is stamped, so staff can record it once the numbers are right."""
    parcel = parcel_of("acs", DELIVERED)
    AcsShipment.objects.filter(pk=parcel.row.pk).update(
        shipment_state=AcsShipmentState.DELIVERED,
        charge_type=AcsChargeType.COD,
    )
    _on_another_order(parcel)

    refusal = gettext(
        "The cash of this voucher is already recorded on another order."
    )

    with pytest.raises(AcsCodSettlementError, match=refusal):
        AcsCod.record_cod_received_outside_acs(
            parcel.row, user=UserAccountFactory(admin=True), note="Cash"
        )

    assert parcel.row.cod_received_outside_acs_at is None
    assert standing_of(parcel) == (DELIVERED, PENDING)
    assert notes_of(parcel) == []
