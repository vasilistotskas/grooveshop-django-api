"""Replace a shipment's voucher with one staff made in the ACS portal (#902).

Store staff sometimes ship an order under a voucher they made by hand in the
ACS portal while the shipment already holds the platform's own unused voucher.
``AcsVoucherRepairs.replace_voucher`` switches the shipment to the portal voucher and
deletes our unused voucher at ACS (recording it as ``REFUSED_DELETE`` if ACS
refuses), without cancelling the shipment or losing tracking / COD payout
reconciliation.
"""

from __future__ import annotations

import unicodedata
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone
from djmoney.money import Money

from emails import send
from order.enum.status import OrderStatus
from order.models.history import OrderHistory
from order.models.order import Order
from order.signals import order_shipment_dispatched
from shipping_acs import client as acs_client
from shipping_acs.admin.shipment import AcsShipmentAdmin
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
    AcsTrackingEvent,
    AcsUnrecognisedVoucher,
)
from shipping_acs.models.unrecognised_voucher import (
    AcsUnrecognisedVoucherResolution,
    AcsUnrecognisedVoucherSource,
)
from shipping_acs.privacy import _order_vouchers, _orders_of_vouchers
from shipping_acs.services.cod import AcsCod
from shipping_acs.services.pickup_lists import AcsPickupLists
from shipping_acs.services.tracking import AcsTracking
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from shipping_acs.tasks.tracking import poll_acs_tracking_batch
from tests.utils.orders import courier_cash_order

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

OURS = "7401573101"
PORTAL = "7401573202"
PORTAL_2 = "7401573303"
CHILD = "7401573203"
CHILD_2 = "7401573304"


class _Acs:
    billing_code = "TEST_BILLING"
    summaries: dict[str, dict] = {}
    summary_calls: list[str] = []
    details: dict[str, list[dict]] = {}
    multipart: dict[str, list[str]] = {}
    deleted: list[str] = []
    delete_error: Exception | None = None
    cod_rows: list[dict] = []
    pickup_list_no: str = ""
    pickup_list_vouchers: list[str] = []

    def tracking_summary(self, voucher_no):
        _Acs.summary_calls.append(voucher_no)
        return _Acs.summaries.get(voucher_no, {})

    def tracking_details(self, voucher_no):
        return list(_Acs.details.get(voucher_no, []))

    def get_multipart_vouchers(self, voucher_no):
        return list(_Acs.multipart.get(voucher_no, []))

    def delete_voucher(self, voucher_no):
        if _Acs.delete_error is not None:
            raise _Acs.delete_error
        _Acs.deleted.append(voucher_no)

    def cod_beneficiary_info(self, *, cod_payment_date="", user_locals="GR"):
        return list(_Acs.cod_rows)

    def issue_pickup_list(self, *, pickup_date=""):
        return {"PickupList_No": _Acs.pickup_list_no}

    def get_pickup_list_vouchers(self, *, pickup_list_no="", pickup_date=""):
        return list(_Acs.pickup_list_vouchers)


@pytest.fixture
def acs(monkeypatch):
    _Acs.summaries = {}
    _Acs.summary_calls = []
    _Acs.details = {}
    _Acs.multipart = {}
    _Acs.deleted = []
    _Acs.delete_error = None
    _Acs.cod_rows = []
    _Acs.pickup_list_no = ""
    _Acs.pickup_list_vouchers = []
    monkeypatch.setattr(acs_client, "AcsClient", _Acs)
    return _Acs


def _as_acs_prints_it(order) -> str:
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

        result = AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        shipment.order.refresh_from_db()
        assert result.voucher_no == PORTAL
        assert shipment.voucher_no == PORTAL
        assert shipment.shipment_state == AcsShipmentState.NEW
        assert shipment.metadata["multipart_vouchers"] == [CHILD]
        assert "orphan_vouchers" not in shipment.metadata
        replaced_list = shipment.metadata["replaced_vouchers"]
        assert len(replaced_list) == 1
        replaced = replaced_list[0]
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

        AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.metadata["multipart_vouchers"] == [CHILD]
        assert shipment.metadata["replaced_vouchers"][0][
            "multipart_vouchers"
        ] == [old_child]
        assert (
            old_child in _order_vouchers([shipment.order_id])[shipment.order_id]
        )
        assert _orders_of_vouchers({old_child}) == {shipment.order_id}
        assert AcsVoucherRepairs._voucher_held_by_a_shipment(old_child)

    def test_replace_with_hand_confirmation_records_staff_note(self, acs):
        shipment = _minted_shipment()
        acs.summaries[PORTAL] = {"voucher_no": PORTAL, "recipient": "ΠΑΠ*****"}

        AcsVoucherRepairs.replace_voucher(
            shipment,
            PORTAL,
            user=None,
            confirmed_by_hand="Checked address and COD in ACS portal.",
        )

        shipment.refresh_from_db()
        assert shipment.voucher_no == PORTAL
        assert (
            shipment.metadata["replaced_vouchers"][0]["confirmed_by"] == "staff"
        )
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

        AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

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

        with pytest.raises(
            AcsVoucherResolutionError, match="already on a pickup list"
        ):
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.summary_calls == []
        assert acs.deleted == []

    def test_refused_when_canceled(self, acs):
        shipment = _minted_shipment(shipment_state=AcsShipmentState.CANCELED)
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(
            AcsVoucherResolutionError, match="shipment is canceled"
        ):
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.summary_calls == []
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

        with pytest.raises(
            AcsVoucherResolutionError, match="no voucher to replace yet"
        ):
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None
        assert acs.summary_calls == []
        assert acs.deleted == []

    def test_refused_when_order_needs_no_voucher(self, acs):
        shipment = _minted_shipment(order_status=OrderStatus.CANCELED)
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(
            AcsVoucherResolutionError, match="no longer needs a voucher"
        ):
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.summary_calls == []
        assert acs.deleted == []

    def test_refused_when_portal_number_held_by_another_shipment(self, acs):
        AcsShipmentFactory(voucher_no=PORTAL)
        shipment = _minted_shipment()
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(
            AcsVoucherResolutionError,
            match=f"Voucher {PORTAL} already belongs to another shipment",
        ):
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.summary_calls == []
        assert acs.deleted == []

    def test_refused_when_portal_number_equals_shipments_own(self, acs):
        shipment = _minted_shipment()
        acs.summaries[OURS] = {
            "voucher_no": OURS,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(
            AcsVoucherResolutionError,
            match=f"Voucher {OURS} is already on this shipment",
        ):
            AcsVoucherRepairs.replace_voucher(shipment, OURS, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.summary_calls == []
        assert acs.deleted == []

    def test_refused_when_not_confirmed_by_acs_or_hand(self, acs):
        shipment = _minted_shipment()
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": "SOMEONE ELSE",
        }

        with pytest.raises(
            AcsVoucherResolutionError, match="does not match the recipient"
        ) as exc_info:
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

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

        with pytest.raises(
            AcsVoucherResolutionError, match="already in progress"
        ):
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.summary_calls == []
        assert acs.deleted == []

    @pytest.mark.parametrize(
        ("state", "has_event"),
        [
            (AcsShipmentState.IN_TRANSIT, False),
            (AcsShipmentState.DELIVERED, False),
            (AcsShipmentState.NEW, True),
        ],
    )
    def test_refused_when_voucher_has_already_moved_at_acs(
        self, acs, state, has_event
    ):
        shipment = _minted_shipment(
            shipment_state=state,
            last_event_at=(
                timezone.now() - timedelta(hours=1) if has_event else None
            ),
        )
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        with pytest.raises(
            AcsVoucherResolutionError, match="already moved at ACS"
        ) as exc_info:
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        assert "Contact ACS support" in str(exc_info.value)
        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert shipment.shipment_state == state
        assert acs.summary_calls == []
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

        with pytest.raises(
            AcsVoucherResolutionError,
            match=f"Voucher {PORTAL} already belongs to another shipment",
        ):
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert acs.deleted == []

    def test_refused_under_lock_when_shipment_moves_during_acs_call(
        self, acs, monkeypatch
    ):
        shipment = _minted_shipment()

        def summary_while_parcel_moves(self, voucher_no):
            AcsShipment.objects.filter(pk=shipment.pk).update(
                shipment_state=AcsShipmentState.IN_TRANSIT,
                last_event_at=timezone.now(),
            )
            return {
                "voucher_no": PORTAL,
                "recipient": _as_acs_prints_it(shipment.order),
            }

        monkeypatch.setattr(
            _Acs, "tracking_summary", summary_while_parcel_moves
        )

        with pytest.raises(
            AcsVoucherResolutionError, match="already moved at ACS"
        ):
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS
        assert shipment.shipment_state == AcsShipmentState.IN_TRANSIT
        assert acs.deleted == []

    def test_refused_when_voucher_changes_between_phases(
        self, acs, monkeypatch
    ):
        shipment = _minted_shipment()

        def summary_while_voucher_changes(self, voucher_no):
            AcsShipment.objects.filter(pk=shipment.pk).update(
                voucher_no=PORTAL_2
            )
            return {
                "voucher_no": PORTAL,
                "recipient": _as_acs_prints_it(shipment.order),
            }

        monkeypatch.setattr(
            _Acs, "tracking_summary", summary_while_voucher_changes
        )

        with pytest.raises(
            AcsVoucherResolutionError,
            match="voucher changed while you were replacing it",
        ):
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == PORTAL_2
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
        AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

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
        with patch.object(send, "send_email"):
            result = AcsCod.reconcile_cod_payouts(
                cod_payment_date=today, silent_for_customer=True
            )

        assert result["linked"] == 1
        assert result["unmatched"] == 0
        payout = AcsCodPayout.objects.get(voucher_no=PORTAL)
        assert payout.shipment_id == shipment.pk


class TestReviewFollowups:
    def test_replace_dialog_does_not_promise_acs_delete(self):
        dialog = AcsShipmentAdmin.replace_voucher.dialog
        description = str(dialog["description"])
        assert "is deleted at ACS" not in description
        assert "asks ACS to delete" in description
        assert "vouchers matching no order" in description

    def test_refused_when_replacing_back_to_our_own_retired_voucher(self, acs):
        shipment = _minted_shipment()
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }
        acs.summaries[OURS] = {
            "voucher_no": OURS,
            "recipient": _as_acs_prints_it(shipment.order),
        }
        acs.delete_error = AcsAPIError(
            alias="ACS_Delete_Voucher", error_message="still pending"
        )
        AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)
        shipment.refresh_from_db()
        assert shipment.metadata["orphan_vouchers"] == [OURS]

        acs.summary_calls.clear()
        with pytest.raises(
            AcsVoucherResolutionError,
            match=f"Voucher {OURS} was already retired from this shipment",
        ):
            AcsVoucherRepairs.replace_voucher(shipment, OURS, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == PORTAL
        assert acs.summary_calls == []

    def test_refused_when_replacing_back_to_already_deleted_retired_voucher(
        self, acs
    ):
        shipment = _minted_shipment()
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }
        acs.summaries[OURS] = {
            "voucher_no": OURS,
            "recipient": _as_acs_prints_it(shipment.order),
        }
        AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)
        shipment.refresh_from_db()
        assert "orphan_vouchers" not in shipment.metadata

        acs.summary_calls.clear()
        with pytest.raises(
            AcsVoucherResolutionError,
            match=f"Voucher {OURS} was already retired from this shipment",
        ):
            AcsVoucherRepairs.replace_voucher(shipment, OURS, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == PORTAL
        assert acs.summary_calls == []

    def test_same_recipient_on_another_unpicked_new_shipment_needs_hand_confirmation(
        self, acs
    ):
        shipment = _minted_shipment()
        other = _minted_shipment(voucher_no="7401573999")
        for order in (shipment.order, other.order):
            order.first_name = "Maria"
            order.last_name = "Papadopoulou"
            order.save(update_fields=["first_name", "last_name"])
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": "MARIA PAPADOPOULOU",
        }

        with pytest.raises(
            AcsVoucherResolutionError,
            match="also has a shipment for the same recipient",
        ) as exc_info:
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)
        assert f"#{other.order_id}" in str(exc_info.value)

        shipment.refresh_from_db()
        assert shipment.voucher_no == OURS

        AcsVoucherRepairs.replace_voucher(
            shipment,
            PORTAL,
            user=None,
            confirmed_by_hand="Checked address and items in ACS portal.",
        )
        shipment.refresh_from_db()
        assert shipment.voucher_no == PORTAL
        assert (
            shipment.metadata["replaced_vouchers"][-1]["confirmed_by"]
            == "staff"
        )

    def test_same_recipient_on_picked_up_new_shipment_needs_no_hand_confirmation(
        self, acs
    ):
        pickup_list = AcsPickupList.objects.create(
            pickup_list_no="PL-HANDED-OVER",
            issued_at=timezone.now(),
            billing_code="TEST_BILLING",
            voucher_count=1,
        )
        shipment = _minted_shipment()
        other = _minted_shipment(
            voucher_no="7401573998", pickup_list=pickup_list
        )
        for order in (shipment.order, other.order):
            order.first_name = "Maria"
            order.last_name = "Papadopoulou"
            order.save(update_fields=["first_name", "last_name"])
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": "MARIA PAPADOPOULOU",
        }

        AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == PORTAL
        assert (
            shipment.metadata["replaced_vouchers"][-1]["confirmed_by"]
            == "ACS_Trackingsummary"
        )

    def test_replace_resets_poll_schedule_and_rearms_stale_alert(
        self, acs, acs_configured_tenant
    ):
        now = timezone.now()
        shipment = _minted_shipment(
            last_polled_at=now - timedelta(hours=1),
            next_poll_at=now + timedelta(hours=6),
            tracking_unknown_since=now - timedelta(days=2),
            stale_alert_sent=True,
        )
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.last_polled_at is None
        assert shipment.next_poll_at is None
        assert shipment.tracking_unknown_since is None
        assert shipment.stale_alert_sent is False

        with (
            patch("django.core.cache.cache.add", return_value=True),
            patch("django.core.cache.cache.delete"),
            patch(
                "shipping_acs.tasks.tracking.poll_acs_tracking_one.apply_async",
                return_value=None,
            ) as mock_dispatch,
        ):
            poll_acs_tracking_batch.run()

        dispatched_ids = [
            call.kwargs["args"][0] for call in mock_dispatch.call_args_list
        ]
        assert shipment.id in dispatched_ids

    def test_pickup_list_skips_shipment_whose_voucher_changed_before_link(
        self, acs, monkeypatch
    ):
        now = timezone.now()
        shipment = _minted_shipment(label_printed_at=now)
        acs.pickup_list_no = "PL-RACE-902"
        acs.pickup_list_vouchers = [OURS]

        real_link = AcsPickupLists._link_pickup_list.__func__

        def link_after_replace(cls, **kwargs):
            AcsShipment.objects.filter(pk=shipment.pk).update(voucher_no=PORTAL)
            return real_link(cls, **kwargs)

        monkeypatch.setattr(
            AcsPickupLists, "_link_pickup_list", classmethod(link_after_replace)
        )

        pickup_list = AcsPickupLists.issue_daily_pickup_list(
            billing_code="TEST_BILLING"
        )

        shipment.refresh_from_db()
        assert pickup_list is not None
        assert shipment.pickup_list_id is None
        assert pickup_list.voucher_count == 0

    def test_second_replace_keeps_both_replaced_vouchers_and_their_children(
        self, acs
    ):
        old_child = "7401573102"
        shipment = _minted_shipment(
            item_quantity=2,
            metadata={
                "create_request": {"Pickup_Date": "2026-12-04"},
                "multipart_vouchers": [old_child],
            },
        )
        recipient = _as_acs_prints_it(shipment.order)
        acs.summaries[PORTAL] = {"voucher_no": PORTAL, "recipient": recipient}
        acs.summaries[PORTAL_2] = {
            "voucher_no": PORTAL_2,
            "recipient": recipient,
        }
        acs.multipart[PORTAL] = [CHILD]
        acs.multipart[PORTAL_2] = [CHILD_2]

        AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)
        AcsVoucherRepairs.replace_voucher(shipment, PORTAL_2, user=None)

        shipment.refresh_from_db()
        shipment.order.refresh_from_db()
        assert shipment.voucher_no == PORTAL_2
        assert shipment.order.tracking_number == PORTAL_2
        assert shipment.metadata["multipart_vouchers"] == [CHILD_2]
        assert "replaced_voucher" not in shipment.metadata
        assert "previous_vouchers" not in shipment.metadata
        history = shipment.metadata["replaced_vouchers"]
        assert [entry["voucher_no"] for entry in history] == [OURS, PORTAL]
        assert history[0]["multipart_vouchers"] == [old_child]
        assert history[1]["multipart_vouchers"] == [CHILD]
        all_numbers = {OURS, old_child, PORTAL, CHILD, PORTAL_2, CHILD_2}
        assert (
            _order_vouchers([shipment.order_id])[shipment.order_id]
            == all_numbers
        )
        for number in all_numbers:
            assert _orders_of_vouchers({number}) == {shipment.order_id}
            assert AcsVoucherRepairs._voucher_held_by_a_shipment(number)

    def test_poll_skips_write_when_voucher_changes_during_acs_call(
        self, acs, monkeypatch
    ):
        shipment = _minted_shipment()

        def summary_while_voucher_changes(self, voucher_no):
            AcsShipment.objects.filter(pk=shipment.pk).update(voucher_no=PORTAL)
            return {
                "voucher_no": voucher_no,
                "shipment_status": 5,
                "delivery_flag": 1,
                "returned_flag": 0,
                "delivery_date": "2026-12-05T10:00:00",
            }

        monkeypatch.setattr(
            _Acs, "tracking_summary", summary_while_voucher_changes
        )
        acs.details[OURS] = [
            {
                "checkpoint_date_time": "2026-12-05T10:00:00",
                "checkpoint_action": "ΠΑΡΑΔΟΘΗΚΕ",
                "checkpoint_location": "ΑΘΗΝΑ",
                "checkpoint_notes": "",
            }
        ]

        returned = AcsTracking.poll_shipment_tracking(shipment)

        shipment.refresh_from_db()
        shipment.order.refresh_from_db()
        assert returned.voucher_no == PORTAL
        assert shipment.voucher_no == PORTAL
        assert shipment.shipment_state == AcsShipmentState.NEW
        assert shipment.last_polled_at is None
        assert shipment.delivery_date is None
        assert AcsTrackingEvent.objects.filter(shipment=shipment).count() == 0
        assert shipment.order.status == OrderStatus.PROCESSING

    def test_refused_delete_of_previously_adopted_voucher_reopens_row(
        self, acs
    ):
        shipment = _minted_shipment()
        recipient = _as_acs_prints_it(shipment.order)
        acs.summaries[PORTAL] = {"voucher_no": PORTAL, "recipient": recipient}
        acs.summaries[PORTAL_2] = {
            "voucher_no": PORTAL_2,
            "recipient": recipient,
        }
        AcsUnrecognisedVoucher.objects.create(
            voucher_no=PORTAL,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
            source=AcsUnrecognisedVoucherSource.PICKUP_LIST,
        )

        AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)
        row = AcsUnrecognisedVoucher.objects.get(voucher_no=PORTAL)
        assert row.resolution == AcsUnrecognisedVoucherResolution.ADOPTED
        assert row.resolved_at is not None

        acs.delete_error = AcsAPIError(
            alias="ACS_Delete_Voucher", error_message="refused"
        )
        AcsVoucherRepairs.replace_voucher(shipment, PORTAL_2, user=None)

        row.refresh_from_db()
        assert row.source == AcsUnrecognisedVoucherSource.REFUSED_DELETE
        assert row.duplicate_of_id == shipment.pk
        assert row.resolved_at is None
        assert row.resolution == ""
        assert row.resolved_by_id is None
        assert row.shipment_id is None

    def test_tracking_number_and_note_commit_with_swap_before_acs_delete(
        self, acs, monkeypatch
    ):
        shipment = _minted_shipment()
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }
        seen_during_delete: dict[str, object] = {}
        dispatched: list[str] = []

        def on_dispatched(sender, tracking_number, **kwargs):
            dispatched.append(tracking_number)

        order_shipment_dispatched.connect(on_dispatched)

        def delete_observes_order(self, voucher_no):
            seen_during_delete["tracking_number"] = (
                Order.objects.filter(pk=shipment.order_id)
                .values_list("tracking_number", flat=True)
                .first()
            )
            seen_during_delete["notes"] = _notes(shipment.order_id)
            _Acs.deleted.append(voucher_no)

        monkeypatch.setattr(_Acs, "delete_voucher", delete_observes_order)

        try:
            AcsVoucherRepairs.replace_voucher(shipment, PORTAL, user=None)
        finally:
            order_shipment_dispatched.disconnect(on_dispatched)

        assert seen_during_delete["tracking_number"] == PORTAL
        assert len(seen_during_delete["notes"]) == 1
        assert dispatched == [PORTAL]

    def test_adopt_voucher_rolls_back_swap_if_tracking_update_fails(
        self, acs, monkeypatch
    ):
        shipment = _minted_shipment(
            voucher_no=None,
            shipment_state=AcsShipmentState.PENDING_CREATION,
            voucher_request_unknown_at=timezone.now() - timedelta(hours=1),
        )
        acs.summaries[PORTAL] = {
            "voucher_no": PORTAL,
            "recipient": _as_acs_prints_it(shipment.order),
        }

        def boom(self, tracking_number, shipping_carrier):
            raise RuntimeError("db write failed")

        monkeypatch.setattr(Order, "add_tracking_info", boom)

        with pytest.raises(RuntimeError, match="db write failed"):
            AcsVoucherRepairs.adopt_voucher(shipment, PORTAL, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None
        assert shipment.voucher_request_unknown_at is not None
