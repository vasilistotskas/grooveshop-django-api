"""Replace a shipment's voucher with one staff made in the ACS portal (#902).

Store staff sometimes ship an order under a voucher they made by hand in the
ACS portal while the shipment already holds the platform's own unused voucher.
``AcsService.replace_voucher`` switches the shipment to the portal voucher and
deletes our unused voucher at ACS (recording it as ``REFUSED_DELETE`` if ACS
refuses), without cancelling the shipment or losing tracking / COD payout
reconciliation.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone
from djmoney.money import Money

from order.enum.status import OrderStatus
from order.models.history import OrderHistory
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsVoucherResolutionError,
)
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import (
    AcsCodPayout,
    AcsPickupList,
    AcsShipment,
    AcsUnrecognisedVoucher,
)
from shipping_acs.models.unrecognised_voucher import (
    AcsUnrecognisedVoucherResolution,
    AcsUnrecognisedVoucherSource,
)
from shipping_acs.services import AcsService
from tests.utils.orders import courier_cash_order

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

OURS = "7401573101"
PORTAL = "7401573202"
CHILD = "7401573203"


class _Acs:
    billing_code = "TEST_BILLING"
    summaries: dict[str, dict] = {}
    multipart: dict[str, list[str]] = {}
    deleted: list[str] = []
    delete_error: Exception | None = None
    cod_rows: list[dict] = []

    def tracking_summary(self, voucher_no):
        return _Acs.summaries.get(voucher_no, {})

    def get_multipart_vouchers(self, voucher_no):
        return list(_Acs.multipart.get(voucher_no, []))

    def delete_voucher(self, voucher_no):
        if _Acs.delete_error is not None:
            raise _Acs.delete_error
        _Acs.deleted.append(voucher_no)

    def cod_beneficiary_info(self, *, cod_payment_date="", user_locals="GR"):
        return list(_Acs.cod_rows)


@pytest.fixture
def acs(monkeypatch):
    from shipping_acs import services

    _Acs.summaries = {}
    _Acs.multipart = {}
    _Acs.deleted = []
    _Acs.delete_error = None
    _Acs.cod_rows = []
    monkeypatch.setattr(services, "AcsClient", _Acs)
    return _Acs


def _as_acs_prints_it(order) -> str:
    import unicodedata

    name = f"{order.first_name} {order.last_name}".upper()
    return "".join(
        c
        for c in unicodedata.normalize("NFD", name)
        if not unicodedata.combining(c)
    )


def _minted_shipment(
    *,
    voucher_no: str | None = OURS,
    shipment_state: AcsShipmentState = AcsShipmentState.NEW,
    order_status: str = OrderStatus.PROCESSING,
    metadata: dict | None = None,
    **kwargs,
):
    order = courier_cash_order(
        status=order_status,
        tracking_number=voucher_no or "",
        shipping_carrier="acs" if voucher_no else "",
    )
    return AcsShipmentFactory(
        order=order,
        voucher_no=voucher_no,
        shipment_state=shipment_state,
        metadata=metadata
        if metadata is not None
        else {"create_request": {"Pickup_Date": "2026-12-04"}},
        **kwargs,
    )


def _notes(order_id: int) -> list[str]:
    return [
        h.new_value["note"]
        for h in OrderHistory.objects.filter(
            order_id=order_id, change_type="NOTE"
        )
        if "voucher" in h.new_value["note"].lower()
    ]


class TestReplaceWithPortalVoucher:
    def test_replace_switches_voucher_settles_unrecognised_and_deletes_old(
        self, acs
    ):
        shipment = _minted_shipment(item_quantity=2)
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }
        acs.multipart[PORTAL] = [CHILD]
        AcsUnrecognisedVoucher.objects.create(
            voucher_no=PORTAL,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )
        AcsUnrecognisedVoucher.objects.create(
            voucher_no=CHILD,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )

        result = AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        shipment.order.refresh_from_db()
        assert result.voucher_no == PORTAL
        assert shipment.voucher_no == PORTAL
        assert shipment.shipment_state == AcsShipmentState.NEW
        assert shipment.metadata["multipart_vouchers"] == [CHILD]
        assert "orphan_vouchers" not in shipment.metadata
        replaced = shipment.metadata["replaced_voucher"]
        assert replaced["voucher_no"] == OURS
        assert replaced["confirmed_by"] == "ACS_Trackingsummary"
        assert replaced["replaced_at"]
        assert replaced["replaced_by_id"] is None
        reason = shipment.history.first().history_change_reason
        assert OURS in reason
        assert PORTAL in reason
        assert acs.deleted == [OURS]
        for number in (PORTAL, CHILD):
            row = AcsUnrecognisedVoucher.objects.get(voucher_no=number)
            assert row.resolution == AcsUnrecognisedVoucherResolution.ADOPTED
            assert row.resolved_at is not None
            assert row.shipment_id == shipment.pk
        assert shipment.order.tracking_number == PORTAL
        assert shipment.order.shipping_carrier == "acs"
        notes = _notes(shipment.order_id)
        assert len(notes) == 1
        assert OURS in notes[0]
        assert PORTAL in notes[0]

    def test_replaced_multipart_children_stay_tied_to_the_order(self, acs):
        # Deleting our main voucher at ACS deletes its children too, but
        # until it does (or when ACS refuses) they are ours and this
        # order's: the order's voucher lookups must still find them.
        from shipping_acs.carrier import _order_vouchers, _orders_of_vouchers

        old_child = "7401573102"
        shipment = _minted_shipment(
            item_quantity=2,
            metadata={
                "create_request": {"Pickup_Date": "2026-12-04"},
                "multipart_vouchers": [old_child],
            },
        )
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }
        acs.multipart[PORTAL] = [CHILD]
        acs.delete_error = AcsAPIError(
            alias="ACS_Delete_Voucher", error_message="refused"
        )

        AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.metadata["multipart_vouchers"] == [CHILD]
        assert shipment.metadata["replaced_voucher"]["multipart_vouchers"] == [
            old_child
        ]
        assert (
            old_child in _order_vouchers([shipment.order_id])[shipment.order_id]
        )
        assert _orders_of_vouchers({old_child}) == {shipment.order_id}
        assert AcsService._voucher_held_by_a_shipment(old_child)

    def test_replace_with_hand_confirmation_records_staff_note(self, acs):
        shipment = _minted_shipment()
        acs.summaries[PORTAL] = {"voucher_no": PORTAL, "recipient": "ΠΑΠ*****"}

        AcsService.replace_voucher(
            shipment,
            PORTAL,
            user=None,
            confirmed_by_hand="Checked address and COD in ACS portal.",
        )

        shipment.refresh_from_db()
        assert shipment.voucher_no == PORTAL
        assert shipment.metadata["replaced_voucher"]["confirmed_by"] == "staff"
        notes = _notes(shipment.order_id)
        assert len(notes) == 1
        assert "Checked address and COD in ACS portal." in notes[0]

    def test_acs_refuses_delete_keeps_replace_and_records_refused_delete(
        self, acs
    ):
        shipment = _minted_shipment(
            metadata={"create_request": {"Pickup_Date": "2026-12-03"}}
        )
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }
        acs.delete_error = AcsAPIError(
            alias="ACS_Delete_Voucher",
            error_message="Cannot delete voucher",
        )

        AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        shipment.order.refresh_from_db()
        assert shipment.voucher_no == PORTAL
        assert shipment.shipment_state == AcsShipmentState.NEW
        assert shipment.metadata["orphan_vouchers"] == [OURS]
        assert shipment.order.tracking_number == PORTAL
        unrecognised = AcsUnrecognisedVoucher.objects.get(voucher_no=OURS)
        assert (
            unrecognised.source == AcsUnrecognisedVoucherSource.REFUSED_DELETE
        )
        assert unrecognised.duplicate_of_id == shipment.pk
        assert unrecognised.pickup_date == date(2026, 12, 3)
        assert unrecognised.resolved_at is None


class TestReplaceRefusals:
    def test_refused_when_on_a_pickup_list(self, acs):
        pickup_list = AcsPickupList.objects.create(
            pickup_list_no="PL-902",
            issued_at=timezone.now(),
            billing_code="TEST_BILLING",
            voucher_count=1,
        )
        shipment = _minted_shipment(pickup_list=pickup_list)
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.deleted == []

    def test_refused_when_canceled(self, acs):
        shipment = _minted_shipment(shipment_state=AcsShipmentState.CANCELED)
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.deleted == []

    def test_refused_when_no_voucher_yet(self, acs):
        shipment = _minted_shipment(
            voucher_no=None,
            shipment_state=AcsShipmentState.PENDING_CREATION,
        )
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None
        assert acs.deleted == []

    def test_refused_when_order_needs_no_voucher(self, acs):
        shipment = _minted_shipment(order_status=OrderStatus.CANCELED)
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.deleted == []

    def test_refused_when_portal_number_held_by_another_shipment(self, acs):
        AcsShipmentFactory(voucher_no=PORTAL)
        shipment = _minted_shipment()
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.deleted == []

    def test_refused_when_portal_number_equals_shipments_own(self, acs):
        shipment = _minted_shipment()
        acs.summaries[OURS] = {
            "voucher_no": OURS,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsService.replace_voucher(shipment, OURS, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.deleted == []

    def test_refused_when_not_confirmed_by_acs_or_hand(self, acs):
        shipment = _minted_shipment()
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": "SOMEONE ELSE",
        }

        with pytest.raises(AcsVoucherResolutionError) as exc_info:
            AcsService.replace_voucher(shipment, PORTAL, user=None)

        assert "adopt it again" not in str(exc_info.value)
        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.deleted == []

    @pytest.mark.parametrize(
        "claim_key",
        ["mint_started_at", "cancel_started_at"],
    )
    def test_refused_when_a_claim_is_in_flight(self, acs, claim_key):
        fresh_claim = (timezone.now() - timedelta(seconds=10)).isoformat()
        shipment = _minted_shipment(metadata={claim_key: fresh_claim})
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.deleted == []


class TestConcurrentReplace:
    def test_concurrent_replace_of_same_portal_number_refuses_loser(
        self, acs, monkeypatch
    ):
        rival = _minted_shipment(voucher_no="7401573199")
        shipment = _minted_shipment()

        def summary_while_rival_saves(self, voucher_no):
            AcsShipment.objects.filter(pk=rival.pk).update(voucher_no=PORTAL)
            return {
                "voucher_no": PORTAL,
                "recipient": _as_acs_prints_it(shipment.order),
            }

        monkeypatch.setattr(_Acs, "tracking_summary", summary_while_rival_saves)

        with pytest.raises(AcsVoucherResolutionError):
            AcsService.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.deleted == []


class TestCodPayoutMatchesReplacedShipment:
    def test_cod_payout_with_portal_pod_attributes_to_replaced_shipment(
        self, acs
    ):
        shipment = _minted_shipment(
            charge_type=AcsChargeType.COD,
            cod_amount=Money(Decimal("42.50"), "EUR"),
        )
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }
        AcsService.replace_voucher(shipment, PORTAL, user=None)

        today = timezone.localdate()
        acs.cod_rows = [
            {
                "POD": PORTAL,
                "COD_Payment_Date": today.isoformat(),
                "Parcel_COD_Amount": "42.50",
                "Customer_Code": "CUST1",
                "Parcel_Sender": "Shop",
                "Parcel_Receiver": _as_acs_prints_it(shipment.order),
            }
        ]
        with patch("shipping_acs.services.send_email"):
            result = AcsService.reconcile_cod_payouts(
                cod_payment_date=today, silent_for_customer=True
            )

        assert result["linked"] == 1
        assert result["unmatched"] == 0
        payout = AcsCodPayout.objects.get(voucher_no=PORTAL)
        assert payout.shipment_id == shipment.pk
