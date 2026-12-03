"""Unit tests for AcsService orchestration."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsError,
    AcsRetryableError,
    AcsUnprintedVouchersError,
    AcsVoucherRequestUnknownError,
)
from shipping_acs.factories import (
    AcsPickupListFactory,
    AcsShipmentFactory,
)
from shipping_acs.models import AcsShipment, AcsTrackingEvent
from shipping_acs.services import (
    AcsService,
    _kg_from_grams,
    _normalize_phone_for_acs,
    _zipcode_for_acs,
)
from tests.utils.orders import courier_cash_order

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Weight helper
# ---------------------------------------------------------------------------


class TestKgFromGrams:
    """Output uses Greek-locale comma-decimal — see services._kg_from_grams."""

    def test_zero_or_none_clamps_to_minimum(self):
        assert _kg_from_grams(None) == "0,5"
        assert _kg_from_grams(0) == "0,5"

    def test_below_minimum_clamps_up(self):
        assert _kg_from_grams(100) == "0,5"  # 0.1 kg → 0.5 floor

    def test_typical_grams_to_kg(self):
        assert _kg_from_grams(2500) == "2,5"

    def test_excessive_weight_clamps_down(self):
        assert _kg_from_grams(10**9) == "999,0"


# ---------------------------------------------------------------------------
# create_voucher_for_order
# ---------------------------------------------------------------------------


@pytest.fixture
def acs_client_mock(monkeypatch):
    """Patch shipping_acs.services.AcsClient so no real HTTP fires."""
    from shipping_acs import services

    class _DummyClient:
        billing_code = "TEST_BILLING"
        last_create_payload: dict | None = None
        last_multipart_call: str | None = None
        last_delete_call: str | None = None

        def create_voucher(self, params, *, request_id):
            _DummyClient.last_create_payload = params
            return {"Voucher_No": "7227891234", "Error_Message": ""}

        def get_multipart_vouchers(self, voucher_no):
            _DummyClient.last_multipart_call = voucher_no
            return ["8052453001", "8052453002"]

        def delete_voucher(self, voucher_no):
            _DummyClient.last_delete_call = voucher_no

        def issue_pickup_list(self, *, pickup_date):
            return {
                "PickupList_No": "9999000111",
                "Unprinted_Found": 0,
                "Error_Message": "",
            }

        def get_pickup_lists(self, *, pickup_date):
            return []

        def get_pickup_list_vouchers(self, *, pickup_list_no, pickup_date):
            from shipping_acs.models import AcsShipment

            return list(
                AcsShipment.objects.filter(
                    voucher_no__isnull=False, pickup_list__isnull=True
                ).values_list("voucher_no", flat=True)
            )

        def tracking_summary(self, voucher_no):
            return {
                "delivery_flag": 0,
                "returned_flag": 0,
                "shipment_status": 4,
            }

        def tracking_details(self, voucher_no):
            return [
                {
                    "checkpoint_date_time": "2025-09-13T14:39:15",
                    "checkpoint_action": "ΕΠΙΤΥΧΗΣ ΦΟΡΤΩΣΗ",
                    "checkpoint_location": "ΑΘΗΝΑ",
                    "checkpoint_notes": "",
                }
            ]

    monkeypatch.setattr(services, "AcsClient", _DummyClient)
    return _DummyClient


class TestCreateVoucherForOrder:
    def test_idempotent_when_voucher_already_set(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        existing = AcsShipmentFactory(order=order, voucher_no="7777")

        result = AcsService.create_voucher_for_order(order)
        assert result.pk == existing.pk
        assert result.voucher_no == "7777"
        assert acs_client_mock.last_create_payload is None

    def test_persists_voucher_no_and_advances_state(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(order=order, item_quantity=1)

        result = AcsService.create_voucher_for_order(order)
        assert result.voucher_no == "7227891234"
        assert result.shipment_state == AcsShipmentState.NEW

    def test_persists_multipart_children_when_quantity_gt_one(
        self, acs_client_mock
    ):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(order=order, item_quantity=3)

        result = AcsService.create_voucher_for_order(order)
        assert result.metadata["multipart_vouchers"] == [
            "8052453001",
            "8052453002",
        ]
        assert acs_client_mock.last_multipart_call == "7227891234"

    def test_writes_tracking_info_on_order(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(order=order)

        AcsService.create_voucher_for_order(order)
        order.refresh_from_db()
        assert order.tracking_number == "7227891234"
        assert order.shipping_carrier == "acs"

    def test_raises_when_no_voucher_returned(self, monkeypatch):
        from order.enum.status import OrderStatus, PaymentStatus
        from shipping_acs import services

        class _BadClient:
            billing_code = "X"

            def create_voucher(self, params, *, request_id):
                return {"Voucher_No": "", "Error_Message": "Invalid address."}

        monkeypatch.setattr(services, "AcsClient", _BadClient)
        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(order=order)

        with pytest.raises(AcsAPIError) as exc_info:
            AcsService.create_voucher_for_order(order)
        assert "Invalid address" in str(exc_info.value)


# ---------------------------------------------------------------------------
# cancel_voucher
# ---------------------------------------------------------------------------


class TestCancelVoucher:
    def test_blocks_when_pickup_list_already_issued(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        pickup = AcsPickupListFactory()
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
            pickup_list=pickup,
        )

        with pytest.raises(AcsAPIError):
            AcsService.cancel_voucher(shipment, reason="customer changed mind")

    def test_calls_delete_when_eligible(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
        )

        AcsService.cancel_voucher(shipment)
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.CANCELED
        assert acs_client_mock.last_delete_call == "7227891234"

    def test_idempotent_for_already_canceled(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.CANCELED,
        )
        AcsService.cancel_voucher(shipment)
        assert acs_client_mock.last_delete_call is None  # no-op


class TestCanCancelVoucher:
    """The one local rule ``cancel_voucher`` applies before it calls ACS and
    the order's ``canBeCanceled`` reads."""

    def test_true_until_the_voucher_is_on_a_pickup_list(self):
        shipment = AcsShipmentFactory(
            with_voucher=True, shipment_state=AcsShipmentState.NEW
        )
        assert AcsService.can_cancel_voucher(shipment) is True

        shipment.pickup_list = AcsPickupListFactory()
        assert AcsService.can_cancel_voucher(shipment) is False

    def test_a_canceled_voucher_has_nothing_left_to_refuse(self):
        shipment = AcsShipmentFactory(
            with_voucher=True,
            shipment_state=AcsShipmentState.CANCELED,
            pickup_list=AcsPickupListFactory(),
        )
        assert AcsService.can_cancel_voucher(shipment) is True

    def test_the_carrier_adapter_answers_with_the_same_rule(self):
        from shipping.interfaces import get_provider

        shipment = AcsShipmentFactory(
            with_voucher=True, pickup_list=AcsPickupListFactory()
        )
        assert get_provider("acs").can_cancel_shipment(shipment) is False


class TestResetShipmentForRemint:
    def test_reset_clears_voucher_and_preserves_history(self):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.CANCELED,
        )

        AcsService.reset_shipment_for_remint(shipment)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None
        assert shipment.shipment_state == AcsShipmentState.PENDING_CREATION
        assert shipment.metadata["previous_vouchers"] == ["7227891234"]

    def test_reset_refuses_non_canceled(self):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
        )

        with pytest.raises(AcsAPIError):
            AcsService.reset_shipment_for_remint(shipment)

        shipment.refresh_from_db()
        assert shipment.voucher_no == "7227891234"

    def test_reset_then_create_voucher_mints_fresh(self, acs_client_mock):
        # End-to-end: after reset, create_voucher_for_order no longer
        # short-circuits on the stale voucher — it mints a fresh one,
        # closing the cancel dead-end.
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="OLD00000",
            shipment_state=AcsShipmentState.CANCELED,
        )

        AcsService.reset_shipment_for_remint(shipment)
        result = AcsService.create_voucher_for_order(order)

        assert result.voucher_no == "7227891234"
        assert result.shipment_state != AcsShipmentState.CANCELED


# ---------------------------------------------------------------------------
# poll_shipment_tracking
# ---------------------------------------------------------------------------


class TestPollShipmentTracking:
    def test_inserts_event_with_fingerprint(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
        )

        result = AcsService.poll_shipment_tracking(shipment)
        assert result.shipment_state == AcsShipmentState.OUT_FOR_DELIVERY
        assert result.last_polled_at is not None
        assert AcsTrackingEvent.objects.filter(shipment=shipment).count() == 1

    def test_idempotent_on_repoll(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
        )

        AcsService.poll_shipment_tracking(shipment)
        AcsService.poll_shipment_tracking(shipment)

        assert AcsTrackingEvent.objects.filter(shipment=shipment).count() == 1

    def test_a_known_voucher_is_polled_again_next_run(self, acs_client_mock):
        shipment = AcsShipmentFactory(
            with_voucher=True,
            tracking_unknown_since=timezone.now() - timedelta(hours=30),
        )

        result = AcsService.poll_shipment_tracking(shipment)

        result.refresh_from_db()
        assert result.tracking_unknown_since is None
        assert result.next_poll_at == result.last_polled_at + timedelta(
            minutes=15
        )

    def test_an_unknown_voucher_backs_off_from_its_first_unknown_answer(
        self, monkeypatch
    ):
        from shipping_acs import services

        class _UnknownVoucherClient:
            def tracking_summary(self, voucher_no):
                return {}

            def tracking_details(self, voucher_no):
                return []

        monkeypatch.setattr(services, "AcsClient", _UnknownVoucherClient)
        shipment = AcsShipmentFactory(
            with_voucher=True, shipment_state=AcsShipmentState.NEW
        )

        first = AcsService.poll_shipment_tracking(shipment)
        first.refresh_from_db()
        assert first.tracking_unknown_since == first.last_polled_at
        assert first.next_poll_at == first.last_polled_at + timedelta(
            minutes=15
        )
        assert first.shipment_state == AcsShipmentState.NEW

        since = timezone.now() - timedelta(hours=24)
        AcsShipment.objects.filter(pk=shipment.pk).update(
            tracking_unknown_since=since
        )
        later = AcsService.poll_shipment_tracking(shipment)
        later.refresh_from_db()
        assert later.tracking_unknown_since == since
        assert (
            later.next_poll_at
            == later.last_polled_at + (later.last_polled_at - since) / 12
        )


@pytest.fixture
def acs_client_mock_delivered(monkeypatch):
    """Variant of ``acs_client_mock`` that drives summaries to DELIVERED.

    Used by the carrier-event → order-status integration tests
    (PR #6 S2). Mirrors the production payload shape: ``delivery_flag=1``
    + ``shipment_status=5`` (delivered) with a non-empty
    ``delivery_date`` so the post-delivery branches in
    ``poll_shipment_tracking`` exercise.
    """
    from shipping_acs import services

    class _DeliveredClient:
        billing_code = "TEST_BILLING"

        def tracking_summary(self, voucher_no):
            return {
                "delivery_flag": 1,
                "returned_flag": 0,
                "shipment_status": 5,
                "delivery_date": "2026-04-30T15:30:00",
            }

        def tracking_details(self, voucher_no):
            return [
                {
                    "checkpoint_date_time": "2026-04-30T15:30:00",
                    "checkpoint_action": "ΠΑΡΑΔΟΘΗΚΕ",
                    "checkpoint_location": "ΑΘΗΝΑ",
                    "checkpoint_notes": "",
                }
            ]

    monkeypatch.setattr(services, "AcsClient", _DeliveredClient)
    return _DeliveredClient


class TestPollShipmentDeliveryTransitions:
    """ACS DELIVERED tracking event → Order status auto-advance.

    PR #6 S2: BoxNow already had this coverage in
    tests/unit/shipping_boxnow/test_service.py
    (test_delivered_transitions_order_to_completed_when_paid +
    test_delivered_pauses_at_delivered_when_payment_pending). ACS
    didn't, so a regression in the auto-advance wiring would not
    have surfaced for the ACS path.
    """

    def test_paid_order_auto_completes_on_delivered(
        self, acs_client_mock_delivered
    ):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998888",
            shipment_state=AcsShipmentState.OUT_FOR_DELIVERY,
        )

        AcsService.poll_shipment_tracking(shipment)

        order.refresh_from_db()
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.DELIVERED
        # PR #2 G — DELIVERED + payment_status=COMPLETED auto-completes.
        assert order.status == OrderStatus.COMPLETED

    def test_paid_delivered_suppresses_completed_email_and_toast(
        self, acs_client_mock_delivered
    ):
        """PR #7: when DELIVERED auto-advances to COMPLETED via the
        carrier path, the customer must not get back-to-back DELIVERED
        + COMPLETED emails or toasts. The DELIVERED transition fires
        normally; COMPLETED is suppressed."""
        from order.enum.status import OrderStatus, PaymentStatus
        from order.models.order import status_update_reservation_key

        order = courier_cash_order(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.COMPLETED,
        )
        AcsShipmentFactory(
            order=order,
            voucher_no="9999998891",
            shipment_state=AcsShipmentState.OUT_FOR_DELIVERY,
        )

        AcsService.poll_shipment_tracking(order.acs_shipment)

        order.refresh_from_db()
        # Sanity: state machine landed at COMPLETED.
        assert order.status == OrderStatus.COMPLETED
        meta = order.metadata or {}
        # Email reservation flag is pre-stamped → email task short-
        # circuits the COMPLETED send.
        completed_email_flag = status_update_reservation_key(
            order.id, OrderStatus.COMPLETED.value
        )
        assert meta.get(completed_email_flag) is True
        # WS suppression flag is set → handle_order_status_changed
        # skips the COMPLETED toast dispatch.
        assert (
            meta.get(f"suppress_status_ws_{OrderStatus.COMPLETED.value}")
            is True
        )
        # DELIVERED's customer notifications were NOT suppressed; only
        # COMPLETED was. The DELIVERED email reservation flag is
        # whatever the email task itself set when it ran (truthy if
        # eager-fired, missing if the task was mocked) — we don't
        # assert on it here. Just confirm the WS suppression flag for
        # DELIVERED is absent.
        assert (
            meta.get(f"suppress_status_ws_{OrderStatus.DELIVERED.value}")
            is None
        )

    def test_unpaid_cod_order_pauses_at_delivered(
        self, acs_client_mock_delivered
    ):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998889",
            shipment_state=AcsShipmentState.OUT_FOR_DELIVERY,
        )

        AcsService.poll_shipment_tracking(shipment)

        order.refresh_from_db()
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.DELIVERED
        # COD — Order pauses at DELIVERED until reconcile_cod_payouts
        # flips payment_status to COMPLETED, then advances.
        assert order.status == OrderStatus.DELIVERED
        assert order.payment_status == PaymentStatus.PENDING

    def test_delivered_walks_through_shipped_when_processing(
        self, acs_client_mock_delivered
    ):
        """ACS can skip an IN_TRANSIT/OUT_FOR_DELIVERY observation
        when a fast COD parcel goes pickup_list → delivered between
        two of our 15-min polls. The order is still at PROCESSING in
        that case (the pickup_list path only advances PENDING →
        PROCESSING). State-machine requires SHIPPED first, so we walk
        the missing step before landing DELIVERED.
        Regression guard for prod order 73 (2026-05-23): shipment_state
        flipped to delivered but order stayed PROCESSING two days.
        """
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998892",
            shipment_state=AcsShipmentState.IN_TRANSIT,
        )

        AcsService.poll_shipment_tracking(shipment)

        order.refresh_from_db()
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.DELIVERED
        # Paid → DELIVERED auto-advances to COMPLETED.
        assert order.status == OrderStatus.COMPLETED

    def test_terminal_order_status_never_regresses(
        self, acs_client_mock_delivered
    ):
        """An admin-set terminal order status (DELIVERED / COMPLETED /
        CANCELED) is never overwritten by polling — the state-machine
        forward-only guard in OrderLifecycleService.update_order_status filters
        backwards moves and ``_apply_order_status_transition`` early-
        returns when ``current_status in TERMINAL_ORDER_STATUSES``."""
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998890",
            shipment_state=AcsShipmentState.DELIVERED,
        )

        AcsService.poll_shipment_tracking(shipment)

        order.refresh_from_db()
        # DELIVERED → COMPLETED is forward, so the previously-COMPLETED
        # order stays COMPLETED. Crucially, we never see backward moves
        # to DELIVERED or any earlier state.
        assert order.status == OrderStatus.COMPLETED


def _acs_client_with_tracking(monkeypatch, *, summary, details):
    """A poll-only client double answering with the given ACS payloads."""
    from shipping_acs import services

    class _Client:
        def tracking_summary(self, voucher_no):
            return dict(summary)

        def tracking_details(self, voucher_no):
            return [dict(row) for row in details]

    monkeypatch.setattr(services, "AcsClient", _Client)
    return _Client


_PRINT_CHECKPOINTS = [
    {
        "checkpoint_date_time": "2026-05-22T16:11:00",
        "checkpoint_action": "ΕΚΤΥΠΩΣΗ ΕΤΙΚΕΤΑΣ ACSCONNECT/WEBTOOLS",
        "checkpoint_location": "ΜΑΡΟΥΣΙ",
        "checkpoint_notes": "",
    },
    {
        "checkpoint_date_time": "2026-05-22T16:30:02",
        "checkpoint_action": "ΕΚΤΥΠΩΣΗ ΚΑΤΑΣΤΑΣΗΣ ΠΑΡΑΛΑΒΗΣ",
        "checkpoint_location": "ΜΑΡΟΥΣΙ",
        "checkpoint_notes": "",
    },
]

# What ACS reports for a parcel sitting at a Smartpoint or in the
# delivery branch's hands: status 5, not delivered, no failure reason.
_AMBIGUOUS_SUMMARY = {
    "delivery_flag": 0,
    "returned_flag": 0,
    "shipment_status": 5,
    "non_delivery_reason_code": "",
}


class TestPollShippedInference:
    """The order must read SHIPPED whenever the parcel has left the sender.

    Two production gaps, both 2026-09-20 on tenant #1:

    * Order 267 — the first summary the poll ever saw was already
      ``attempted`` (status 5 with a non-delivery reason). ATTEMPTED was
      not a "shipped" state, so the order stayed PROCESSING for the ten
      days ACS held the parcel at the branch.
    * Order 284 — the summary said status 5 / not delivered / no reason
      for the whole time the parcel waited at a Smartpoint locker. That
      maps to ``current`` = ``new``, so neither the shipment nor the
      order ever moved, although the tracking history showed the pickup
      scan, the hub and the arrival at the branch.
    """

    def test_attempted_bridges_processing_to_shipped(self, monkeypatch):
        from order.enum.status import OrderStatus, PaymentStatus

        _acs_client_with_tracking(
            monkeypatch,
            summary={
                "delivery_flag": 0,
                "returned_flag": 0,
                "shipment_status": 5,
                "non_delivery_reason_code": "ΕΝΤΟΛΗ ΠΑΡΑΛΑΒΗΣ ΑΠΟ ΓΡΑΦΕΙΟ",
            },
            details=[],
        )
        order = courier_cash_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9804659524",
            shipment_state=AcsShipmentState.NEW,
        )

        AcsService.poll_shipment_tracking(shipment)

        shipment.refresh_from_db()
        order.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.ATTEMPTED
        assert order.status == OrderStatus.SHIPPED

    def test_a_pickup_scan_lifts_new_to_in_transit(self, monkeypatch):
        from order.enum.status import OrderStatus, PaymentStatus

        _acs_client_with_tracking(
            monkeypatch,
            summary=_AMBIGUOUS_SUMMARY,
            details=[
                *_PRINT_CHECKPOINTS,
                {
                    "checkpoint_date_time": "2026-09-14T13:31:00",
                    "checkpoint_action": "ΠΑΡΑΛΑΒΗ ΑΠΟ ΑΠΟΣΤΟΛΕΑ",
                    "checkpoint_location": "ΜΑΡΟΥΣΙ",
                    "checkpoint_notes": "ΚΑ****ΟΥ",
                },
            ],
        )
        order = courier_cash_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9806718073",
            shipment_state=AcsShipmentState.NEW,
        )

        AcsService.poll_shipment_tracking(shipment)

        shipment.refresh_from_db()
        order.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.IN_TRANSIT
        assert order.status == OrderStatus.SHIPPED

    def test_print_checkpoints_alone_keep_the_parcel_new(self, monkeypatch):
        """Prod order 83: label and pickup-list printed, never handed
        over, 121 days later still exactly these two checkpoints."""
        from order.enum.status import OrderStatus, PaymentStatus

        _acs_client_with_tracking(
            monkeypatch,
            summary={
                "delivery_flag": "",
                "returned_flag": "",
                "shipment_status": "",
            },
            details=_PRINT_CHECKPOINTS,
        )
        order = courier_cash_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9773485551",
            shipment_state=AcsShipmentState.NEW,
        )

        AcsService.poll_shipment_tracking(shipment)

        shipment.refresh_from_db()
        order.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.NEW
        assert order.status == OrderStatus.PROCESSING

    def test_the_lift_does_not_flap_once_in_transit(self, monkeypatch):
        """A later poll with the same ambiguous summary must not move the
        shipment back to ``new`` — the history still holds the scan."""
        _acs_client_with_tracking(
            monkeypatch,
            summary=_AMBIGUOUS_SUMMARY,
            details=[
                *_PRINT_CHECKPOINTS,
                {
                    "checkpoint_date_time": "2026-09-14T13:31:00",
                    "checkpoint_action": "ΠΑΡΑΛΑΒΗ (SCAN)",
                    "checkpoint_location": "ΜΑΡΟΥΣΙ",
                    "checkpoint_notes": "",
                },
            ],
        )
        shipment = AcsShipmentFactory(
            voucher_no="9806718074",
            shipment_state=AcsShipmentState.IN_TRANSIT,
        )

        AcsService.poll_shipment_tracking(shipment)
        AcsService.poll_shipment_tracking(shipment)

        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.IN_TRANSIT


@pytest.fixture
def acs_client_mock_returned(monkeypatch):
    """Variant of ``acs_client_mock`` that drives summaries to RETURNED.

    Mirrors the production payload for a returned-to-sender parcel:
    per the ACS web-services doc, ``shipment_status`` 7 pairs
    ``returned_flag=1`` with ``delivery_flag=1`` (the delivery back to
    the sender) — ``from_tracking_summary`` must classify that as
    RETURNED, not DELIVERED.
    """
    from shipping_acs import services

    class _ReturnedClient:
        billing_code = "TEST_BILLING"

        def tracking_summary(self, voucher_no):
            return {
                "delivery_flag": 1,
                "returned_flag": 1,
                "shipment_status": 7,
                "delivery_date": "2026-07-20T11:00:00",
            }

        def tracking_details(self, voucher_no):
            return [
                {
                    "checkpoint_date_time": "2026-07-20T11:00:00",
                    "checkpoint_action": "ΕΠΙΣΤΡΟΦΗ ΣΤΟΝ ΑΠΟΣΤΟΛΕΑ",
                    "checkpoint_location": "ΑΘΗΝΑ",
                    "checkpoint_notes": "",
                }
            ]

    monkeypatch.setattr(services, "AcsClient", _ReturnedClient)
    return _ReturnedClient


class TestPollShipmentReturnTransitions:
    """ACS RETURNED tracking event → Order status auto-advance.

    Regression guards for prod orders 179 & 189 (2026-07-20 /
    2026-07-24): the poll saw ``returned_flag=1`` while the orders
    still sat at PROCESSING, the direct PROCESSING → RETURNED
    transition was rejected by the state machine on every poll, and
    the returns were never recorded.
    """

    def test_returned_walks_through_shipped_when_processing(
        self, acs_client_mock_returned
    ):
        from order.enum.status import OrderStatus, PaymentStatus
        from order.models.order import status_update_reservation_key

        order = courier_cash_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998893",
            shipment_state=AcsShipmentState.IN_TRANSIT,
        )

        AcsService.poll_shipment_tracking(shipment)

        order.refresh_from_db()
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.RETURNED
        assert order.status == OrderStatus.RETURNED

        # The bridge's SHIPPED hop is customer-silent — a "your order
        # is on the way" email/toast moments before the return
        # notification would mislead.
        meta = order.metadata or {}
        shipped_email_flag = status_update_reservation_key(
            order.id, OrderStatus.SHIPPED.value
        )
        assert meta.get(shipped_email_flag) is True
        assert (
            meta.get(f"suppress_status_ws_{OrderStatus.SHIPPED.value}") is True
        )
        # ...while RETURNED notifies the customer normally.
        assert (
            meta.get(f"suppress_status_ws_{OrderStatus.RETURNED.value}") is None
        )

    def test_returned_direct_from_shipped_needs_no_bridge(
        self, acs_client_mock_returned
    ):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998894",
            shipment_state=AcsShipmentState.OUT_FOR_DELIVERY,
        )

        AcsService.poll_shipment_tracking(shipment)

        order.refresh_from_db()
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.RETURNED
        assert order.status == OrderStatus.RETURNED
        # No bridge ran — SHIPPED notifications were never suppressed.
        meta = order.metadata or {}
        assert (
            meta.get(f"suppress_status_ws_{OrderStatus.SHIPPED.value}") is None
        )


# ---------------------------------------------------------------------------
# issue_daily_pickup_list
# ---------------------------------------------------------------------------


class TestIssueDailyPickupList:
    def test_no_candidates_returns_none(self, acs_client_mock):
        result = AcsService.issue_daily_pickup_list()
        assert result is None

    def test_creates_pickup_list_and_links_shipments(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order_a = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        order_b = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(
            order=order_a,
            voucher_no="7227891111",
            shipment_state=AcsShipmentState.NEW,
        )
        AcsShipmentFactory(
            order=order_b,
            voucher_no="7227891222",
            shipment_state=AcsShipmentState.NEW,
        )

        result = AcsService.issue_daily_pickup_list()
        assert result is not None
        assert result.pickup_list_no == "9999000111"
        assert result.voucher_count == 2

        for shipment in AcsShipment.objects.filter(
            voucher_no__in=["7227891111", "7227891222"]
        ):
            assert shipment.pickup_list_id == result.id

    def test_links_only_the_vouchers_acs_put_on_the_manifest(self, monkeypatch):
        # ACS scopes a manifest by Pickup_Date, so vouchers minted on
        # earlier days are not covered: on 2026-09-02 it listed 2 of 9
        # candidates. Linking every candidate would file the other seven
        # under a manifest the courier never received them on, and hide
        # them from the run that could still get them collected.
        today = self._candidate("7227891111")
        straggler = self._candidate("7227899999")
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": "9803819281",
                "Unprinted_Found": 0,
                "Error_Message": "",
            },
            vouchers={"9803819281": ["7227891111"]},
        )

        result = AcsService.issue_daily_pickup_list()

        assert result.pickup_list_no == "9803819281"
        today.refresh_from_db()
        straggler.refresh_from_db()
        assert today.pickup_list_id == result.id
        assert straggler.pickup_list_id is None
        assert result.voucher_count == 1

    def test_links_every_candidate_when_membership_is_unreadable(
        self, monkeypatch
    ):
        # A transient failure of the membership call must not be read as
        # "the manifest is empty" — that would leave a real manifest with
        # nothing attached.
        from shipping_acs import services

        shipment = self._candidate("7227891111")

        class _NoDisplayClient:
            billing_code = "TEST_BILLING"

            def issue_pickup_list(self, *, pickup_date):
                return {
                    "PickupList_No": "9803819281",
                    "Unprinted_Found": 0,
                    "Error_Message": "",
                }

            def get_pickup_list_vouchers(self, *, pickup_list_no, pickup_date):
                raise AcsError("display voucher unavailable")

        monkeypatch.setattr(services, "AcsClient", _NoDisplayClient)

        result = AcsService.issue_daily_pickup_list()

        shipment.refresh_from_db()
        assert shipment.pickup_list_id == result.id

    def test_skips_when_single_flight_lock_held(self, acs_client_mock):
        # When another run (beat vs. admin "issue now") already holds the
        # lock, issue is skipped (returns None) and the unlocked body —
        # which makes the ACS_Issue_Pickup_List call — never runs, so the
        # manifest is not double-issued.
        from unittest.mock import patch

        with (
            patch(
                "shipping_acs.services.AcsService._issue_pickup_list_unlocked"
            ) as mock_unlocked,
            patch("django.core.cache.cache.add", return_value=False),
        ):
            result = AcsService.issue_daily_pickup_list()

        assert result is None
        mock_unlocked.assert_not_called()

    # -- Failure surfacing -------------------------------------------------
    #
    # Regression guard for the 2026-08-20 → 09-03 outage: with candidate
    # vouchers waiting, ACS returning no PickupList_No was logged as an
    # INFO "assuming nothing to issue" and reported to Celery as SUCCESS.
    # No pickup list was issued for 14 days and 8 parcels sat uncollected
    # while every dashboard stayed green.

    def _client_returning(
        self,
        monkeypatch,
        payload,
        lists=None,
        vouchers=None,
        lists_error=False,
    ):
        from shipping_acs import services

        class _RefusingClient:
            billing_code = "TEST_BILLING"

            def issue_pickup_list(self, *, pickup_date):
                return payload

            def get_pickup_lists(self, *, pickup_date):
                if lists_error:
                    raise AcsError("ACS unreachable")
                return lists or []

            def get_pickup_list_vouchers(self, *, pickup_list_no, pickup_date):
                return (vouchers or {}).get(pickup_list_no, [])

        monkeypatch.setattr(services, "AcsClient", _RefusingClient)

    def _candidate(self, voucher_no, printed_at=None):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        return AcsShipmentFactory(
            order=order,
            voucher_no=voucher_no,
            shipment_state=AcsShipmentState.NEW,
            label_printed_at=printed_at,
        )

    def test_raises_when_acs_issues_no_list_despite_candidates(
        self, monkeypatch
    ):
        self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError) as exc_info:
            AcsService.issue_daily_pickup_list()

        # No ACS message to quote, so the fallback has to carry enough to
        # act on: which date, and how many vouchers went unclaimed.
        assert "no PickupList_No" in str(exc_info.value)
        assert "1 candidate voucher(s)" in str(exc_info.value)

    def test_the_refusal_log_names_the_blocking_voucher_and_order(
        self, monkeypatch, caplog
    ):
        """A count is not enough to act on.

        ACS refused on 2026-09-10 and 09-11 with Unprinted_Found=0 and an
        empty Error_Message. The log said "1 candidate voucher(s)" and
        nothing more, so working out WHICH parcel was holding up the
        manifest meant re-running the candidate query by hand against
        production. The voucher and its order are right there in the
        query the method already ran.
        """
        import logging

        shipment = self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with (
            caplog.at_level(logging.ERROR, logger="shipping_acs.services"),
            pytest.raises(AcsAPIError),
        ):
            AcsService.issue_daily_pickup_list()

        logged = " | ".join(
            r.getMessage()
            for r in caplog.records
            if r.name == "shipping_acs.services"
        )
        assert "7227891111" in logged, (
            "the refusal log does not name the voucher that blocked the "
            "manifest — the count alone cannot be acted on"
        )
        assert f"order #{shipment.order_id}" in logged

    # -- The silent form of the unprinted refusal --------------------------
    #
    # Production: voucher 9818420312 (2026-10-22 named, 10-23 silent) and
    # 9819787972 (10-27 named, 10-28 silent). Once a voucher stays
    # unprinted into a later day ACS stops naming it and answers with the
    # empty shape. It is still the unprinted refusal.

    _SILENT = {
        "PickupList_No": None,
        "Unprinted_Found": 0,
        "Error_Message": None,
        "Unprinted_Vouchers": [],
    }

    def test_silent_shape_with_every_candidate_unprinted_is_the_refusal(
        self, monkeypatch, caplog
    ):
        import logging

        a = self._candidate("7227891111")
        b = self._candidate("7227892222")
        self._client_returning(monkeypatch, dict(self._SILENT))

        with (
            caplog.at_level(logging.INFO, logger="shipping_acs.services"),
            pytest.raises(AcsUnprintedVouchersError) as exc_info,
        ):
            AcsService.issue_daily_pickup_list()

        assert sorted(exc_info.value.raw["Unprinted_Vouchers"]) == [
            a.voucher_no,
            b.voucher_no,
        ]
        levels = {
            r.levelno
            for r in caplog.records
            if r.name == "shipping_acs.services"
            and "did not name" in r.getMessage()
        }
        assert levels == {logging.WARNING}
        assert not [
            r
            for r in caplog.records
            if r.name == "shipping_acs.services" and r.levelno >= logging.ERROR
        ]

    def test_silent_shape_with_one_printed_candidate_stays_loud(
        self, monkeypatch, caplog
    ):
        import logging

        self._candidate("7227891111")
        self._candidate("7227892222", printed_at=timezone.now())
        self._client_returning(monkeypatch, dict(self._SILENT))

        with (
            caplog.at_level(logging.WARNING, logger="shipping_acs.services"),
            pytest.raises(AcsAPIError) as exc_info,
        ):
            AcsService.issue_daily_pickup_list()

        assert not isinstance(exc_info.value, AcsUnprintedVouchersError)
        assert any(
            r.levelno == logging.ERROR and r.name == "shipping_acs.services"
            for r in caplog.records
        )

    def test_documented_refusal_still_names_acs_vouchers(self, monkeypatch):
        self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": None,
                "Unprinted_Found": 1,
                "Unprinted_Vouchers": ["9800000009"],
                "Error_Message": "ACS refused",
            },
        )

        with pytest.raises(AcsUnprintedVouchersError) as exc_info:
            AcsService.issue_daily_pickup_list()

        assert exc_info.value.raw["Unprinted_Vouchers"] == ["9800000009"]

    def test_a_day_of_only_dead_vouchers_is_a_noop_not_a_failure(
        self, monkeypatch, caplog
    ):
        """ACS is right when it says nothing is eligible.

        The call takes a DATE and no voucher list — ACS chooses the
        vouchers, scoped by Pickup_Date. A voucher minted days ago and
        never scanned is not eligible for today's list and never will
        be, so a null PickupList_No with Unprinted_Found=0 is the
        documented "nothing eligible" answer, not a refusal.

        Production 2026-09-10 and 09-11: the only candidate was voucher
        9803334192 (minted 09-01, never scanned). Treating that as a
        failure produced two days of red Celery tasks and an alert email
        over a parcel that did not exist. ``check_stale_acs_shipments``
        already owns dead rows like it.
        """
        import logging

        dead = self._candidate("9803334192", printed_at=timezone.now())
        AcsShipment.objects.filter(pk=dead.pk).update(
            created_at=timezone.now() - timedelta(days=9), last_event_at=None
        )
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with caplog.at_level(logging.WARNING, logger="shipping_acs.services"):
            result = AcsService.issue_daily_pickup_list()

        assert result is None, (
            "a day whose only candidate is a voucher ACS will never "
            "collect raised instead of doing nothing"
        )
        logged = " | ".join(
            r.getMessage()
            for r in caplog.records
            if r.name == "shipping_acs.services"
        )
        assert "9803334192" in logged, (
            "the no-op has to name the dead voucher, or the reason the "
            "manifest is empty is invisible"
        )
        assert f"order #{dead.order_id}" in logged

    def test_a_reminted_voucher_is_never_treated_as_dead(self, monkeypatch):
        """``created_at`` dates the row, not the voucher.

        ``reset_shipment_for_remint`` clears ``voucher_no`` and leaves
        ``created_at`` untouched, so an order cancelled weeks ago and
        re-minted today carries an old row date. If its previous voucher
        never scanned, ``last_event_at`` is still NULL — the brand-new
        voucher would look dead on the day it was issued and its refusal
        would be swallowed. The reset records the old number in
        ``metadata["previous_vouchers"]``; that is the signal.
        """
        reminted = self._candidate("9806718073", printed_at=timezone.now())
        AcsShipment.objects.filter(pk=reminted.pk).update(
            created_at=timezone.now() - timedelta(days=30),
            last_event_at=None,
            metadata={"previous_vouchers": ["9803334192"]},
        )
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError):
            AcsService.issue_daily_pickup_list()

    def test_one_live_candidate_still_makes_a_refusal_a_failure(
        self, monkeypatch
    ):
        """The suppression above must not swallow a real problem.

        A live voucher among the dead ones means a parcel IS waiting, so
        ACS declining to issue is a failure that has to be raised.
        """
        dead = self._candidate("9803334192", printed_at=timezone.now())
        AcsShipment.objects.filter(pk=dead.pk).update(
            created_at=timezone.now() - timedelta(days=9), last_event_at=None
        )
        self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError):
            AcsService.issue_daily_pickup_list()

    def test_a_recent_voucher_with_no_tracking_yet_is_not_dead(
        self, monkeypatch
    ):
        """Staleness is what makes a voucher dead, not a missing scan.

        A voucher minted this morning has no tracking event either. If
        that counted as dead, the very first refusal of a real parcel
        would be silently swallowed.
        """
        self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError):
            AcsService.issue_daily_pickup_list()

    def test_raises_with_acs_message_and_offending_voucher_numbers(
        self, monkeypatch
    ):
        self._candidate("7227891111")
        self._candidate("7227891222")
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": None,
                "Unprinted_Found": 2,
                "Error_Message": "Αδύνατη η έκδοση λίστας παραλαβής.",
                "Unprinted_Vouchers": ["7227891111", "7227891222"],
            },
        )

        with pytest.raises(AcsUnprintedVouchersError) as exc_info:
            AcsService.issue_daily_pickup_list()

        error = exc_info.value
        assert "Αδύνατη η έκδοση" in str(error)
        # The raw envelope must survive onto the exception: the voucher
        # numbers are the only actionable part of ACS's rejection.
        assert error.raw["Unprinted_Vouchers"] == [
            "7227891111",
            "7227891222",
        ]

    def test_a_refusal_naming_nothing_unprinted_is_a_plain_api_error(
        self, monkeypatch
    ):
        """Only the documented unprinted refusal gets its own type — the
        daily task reports it as a status. Anything else must still be
        an ordinary ``AcsAPIError`` so the task keeps failing on it."""
        self._candidate("7227891111", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
        )

        with pytest.raises(AcsAPIError) as exc_info:
            AcsService.issue_daily_pickup_list()

        assert not isinstance(exc_info.value, AcsUnprintedVouchersError)

    def test_no_pickup_list_row_is_created_on_refusal(self, monkeypatch):
        from shipping_acs.models import AcsPickupList

        shipment = self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {"PickupList_No": "", "Unprinted_Found": 1, "Error_Message": "no"},
        )

        with pytest.raises(AcsAPIError):
            AcsService.issue_daily_pickup_list()

        assert not AcsPickupList.objects.exists()
        shipment.refresh_from_db()
        assert shipment.pickup_list_id is None

    def test_warns_which_candidates_are_unprinted_before_calling_acs(
        self, monkeypatch, caplog
    ):
        import logging

        self._candidate("7227891111")
        self._candidate("7227891222", printed_at=timezone.now())
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": "9999000111",
                "Unprinted_Found": 0,
                "Error_Message": "",
            },
        )

        with caplog.at_level(logging.WARNING, logger="shipping_acs.services"):
            AcsService.issue_daily_pickup_list()

        warnings = [
            r.getMessage()
            for r in caplog.records
            if "label_printed_at" in r.getMessage()
        ]
        assert len(warnings) == 1
        # Names the unprinted one and only that one.
        assert "7227891111" in warnings[0]
        assert "7227891222" not in warnings[0]

    # -- Reconciliation ----------------------------------------------------
    #
    # Prod 2026-09-02: the 16:30 call CREATED list 9803819281 over two
    # vouchers and answered without a PickupList_No. Believing the
    # response left the manifest invisible — no row, no linkage — while
    # ACS refused to print those vouchers because they were already
    # listed. The response is not the only source of truth; ACS's own
    # records are.

    def test_adopts_a_manifest_acs_created_but_did_not_report(
        self, monkeypatch
    ):
        from shipping_acs.models import AcsPickupList

        listed = self._candidate("7227891111")
        untouched = self._candidate("7227899999")
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
            lists=[{"PickupList_No": "9803819281", "List_Vouchers_Count": 1}],
            vouchers={"9803819281": ["7227891111"]},
        )

        result = AcsService.issue_daily_pickup_list()

        assert result is not None
        assert result.pickup_list_no == "9803819281"
        assert AcsPickupList.objects.count() == 1
        assert result.metadata["adopted_from"] == "ACS_Get_Pickup_Lists"

        # Only the voucher ACS actually listed gets attached.
        listed.refresh_from_db()
        untouched.refresh_from_db()
        assert listed.pickup_list_id == result.id
        assert untouched.pickup_list_id is None

    def test_adoption_is_idempotent_across_runs(self, monkeypatch):
        from shipping_acs.models import AcsPickupList

        self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
            lists=[{"PickupList_No": "9803819281", "List_Vouchers_Count": 1}],
            vouchers={"9803819281": ["7227891111"]},
        )

        first = AcsService.issue_daily_pickup_list()
        # Second run: the shipment is already linked, so it is no longer a
        # candidate — the run stops at the guard and must neither
        # duplicate the manifest row nor double-count its vouchers.
        second = AcsService.issue_daily_pickup_list()

        assert second is None
        assert AcsPickupList.objects.count() == 1
        first.refresh_from_db()
        assert first.voucher_count == 1

    def test_raises_when_acs_holds_no_manifest_either(self, monkeypatch):
        self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {"PickupList_No": None, "Unprinted_Found": 0, "Error_Message": ""},
            lists=[],
        )

        with pytest.raises(AcsAPIError):
            AcsService.issue_daily_pickup_list()

    def test_unreachable_reconciliation_does_not_mask_the_failure(
        self, monkeypatch
    ):
        self._candidate("7227891111")
        self._client_returning(
            monkeypatch,
            {
                "PickupList_No": None,
                "Unprinted_Found": 1,
                "Error_Message": "Unprinted vouchers found.",
            },
            lists_error=True,
        )

        with pytest.raises(AcsAPIError) as exc_info:
            AcsService.issue_daily_pickup_list()
        assert "Unprinted vouchers found" in str(exc_info.value)


# ---------------------------------------------------------------------------
# fetch_label_bytes — the local mirror of ACS-side "printed" state
# ---------------------------------------------------------------------------


class TestFetchLabelBytes:
    @staticmethod
    def _client(monkeypatch, calls):
        from shipping_acs import services

        class _PrintingClient:
            billing_code = "TEST_BILLING"

            def print_voucher(self, voucher_no, print_type):
                calls.append((voucher_no, print_type))
                return b"%PDF-1.4 label"

        monkeypatch.setattr(services, "AcsClient", _PrintingClient)

    def _shipment(self):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        return AcsShipmentFactory(
            order=order,
            voucher_no="7227891111",
            shipment_state=AcsShipmentState.NEW,
        )

    def test_stamps_label_printed_at(self, monkeypatch):
        calls: list = []
        self._client(monkeypatch, calls)
        shipment = self._shipment()
        assert shipment.label_printed_at is None

        pdf = AcsService.fetch_label_bytes(shipment)

        assert pdf == b"%PDF-1.4 label"
        assert calls == [("7227891111", 1)]
        shipment.refresh_from_db()
        assert shipment.label_printed_at is not None

    def test_first_print_wins(self, monkeypatch):
        calls: list = []
        self._client(monkeypatch, calls)
        shipment = self._shipment()

        AcsService.fetch_label_bytes(shipment)
        shipment.refresh_from_db()
        first = shipment.label_printed_at

        AcsService.fetch_label_bytes(shipment)
        shipment.refresh_from_db()
        assert shipment.label_printed_at == first

    def test_never_stamps_without_a_voucher(self, monkeypatch):
        calls: list = []
        self._client(monkeypatch, calls)
        shipment = self._shipment()
        shipment.voucher_no = None
        shipment.save(update_fields=["voucher_no"])

        with pytest.raises(AcsAPIError):
            AcsService.fetch_label_bytes(shipment)

        shipment.refresh_from_db()
        assert shipment.label_printed_at is None
        assert calls == []


# ---------------------------------------------------------------------------
# Field normalizers — locked after order 57 (2026-05-15) was rejected by ACS
# with "Error fill data error" because the customer's zipcode "848 00"
# (Greek convention) and PhoneNumberField's E.164 "+306989424342" were
# passed verbatim. ACS sample payload uses digits-only zipcode + bare
# 10-digit local phone.
# ---------------------------------------------------------------------------


class TestZipcodeForAcs:
    """A valid postcode goes out without its space; an invalid one is
    refused locally, naming the field.

    Prod order 316 (2026-09-24): four letters typed as the postcode were
    reduced to ``""`` by the old digits-only filter, and ACS answered
    the voucher with its generic "fill data error", which names nothing.
    """

    @staticmethod
    def _country(pattern=r"\d{3} ?\d{2}"):
        from country.factories import CountryFactory

        # Written after creation: the factory get-or-creates on
        # ``alpha_2``, which would ignore a pattern passed as a default.
        country = CountryFactory()
        country.postal_code_pattern = pattern
        country.save(update_fields=["postal_code_pattern"])
        return country

    @classmethod
    def _order(cls, zipcode, *, pattern=r"\d{3} ?\d{2}"):
        from types import SimpleNamespace

        return SimpleNamespace(
            id=316, country=cls._country(pattern), zipcode=zipcode
        )

    def test_strips_the_space_from_a_valid_greek_postcode(self):
        assert _zipcode_for_acs(self._order("848 00"), "GR") == "84800"

    def test_a_valid_postcode_passes_unchanged(self):
        assert _zipcode_for_acs(self._order("17778"), "GR") == "17778"

    def test_letters_are_refused_naming_the_field(self):
        with pytest.raises(AcsAPIError) as exc_info:
            _zipcode_for_acs(self._order("ΑΘΗΝ"), "GR")

        assert exc_info.value.alias == "ACS_Create_Voucher"
        assert "Recipient_Zipcode" in exc_info.value.error_message
        # Not retryable: nothing changes until someone edits the order.
        assert not isinstance(exc_info.value, AcsRetryableError)

    def test_blank_is_refused(self):
        with pytest.raises(AcsAPIError):
            _zipcode_for_acs(self._order(""), "GR")

    def test_a_country_without_a_pattern_accepts_any_postcode(self):
        assert _zipcode_for_acs(self._order("AB 12", pattern=""), "GR") == (
            "AB12"
        )

    def test_the_refusal_releases_the_claim_and_records_the_error(
        self, acs_client_mock
    ):
        """Refused before any ACS call: the row must be ready for
        "Issue ACS voucher now" the moment the order is corrected."""
        from order.enum.status import OrderStatus, PaymentStatus
        from pay_way.factories import PayWayFactory

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            pay_way=PayWayFactory(),
            country=self._country(),
            zipcode="ΑΘΗΝ",
        )
        shipment = AcsShipmentFactory(order=order)

        with pytest.raises(AcsAPIError):
            AcsService.create_voucher_for_order(order)

        assert acs_client_mock.last_create_payload is None
        shipment.refresh_from_db()
        assert "mint_started_at" not in shipment.metadata
        assert "Recipient_Zipcode" in shipment.metadata["last_error"]["error"]
        assert shipment.voucher_no is None


class TestNormalizePhoneForAcs:
    def test_strips_e164_country_code(self):
        assert _normalize_phone_for_acs("+306989424342") == "6989424342"

    def test_strips_double_zero_country_code(self):
        assert _normalize_phone_for_acs("00306989424342") == "6989424342"

    def test_local_format_unchanged(self):
        assert _normalize_phone_for_acs("6989424342") == "6989424342"

    def test_blank_returns_empty(self):
        assert _normalize_phone_for_acs("") == ""
        assert _normalize_phone_for_acs(None) == ""

    def test_phonenumber_object_uses_national_number(self):
        # PhoneNumberField returns a phonenumbers.PhoneNumber whose
        # ``national_number`` is the canonical local-format integer.
        # We can't easily import phonenumbers here without adding a
        # dependency to the test setup, so simulate with a stub object.
        class _PhoneStub:
            national_number = 6989424342

        assert _normalize_phone_for_acs(_PhoneStub()) == "6989424342"

    def test_ambiguous_length_left_untouched(self):
        # 30 prefix + 9 digits doesn't match the 10-digit local rule —
        # leave it so ACS rejects loudly instead of silently truncating.
        assert _normalize_phone_for_acs("30123456789") == "30123456789"


# ---------------------------------------------------------------------------
# last_error persistence
# ---------------------------------------------------------------------------


class TestLastErrorPersisted:
    """``_record_last_error`` must capture the failing payload so admins
    can diagnose ACS rejections without re-running the request builder."""

    def test_writes_request_and_error_to_metadata_when_voucher_no_empty(
        self, monkeypatch
    ):
        from order.enum.status import OrderStatus, PaymentStatus
        from shipping_acs import services

        class _BadClient:
            billing_code = "X"

            def create_voucher(self, params, *, request_id):
                return {
                    "Voucher_No": "",
                    "Error_Message": "ACS:Error fill data error",
                }

        monkeypatch.setattr(services, "AcsClient", _BadClient)
        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(order=order)

        with pytest.raises(AcsAPIError):
            AcsService.create_voucher_for_order(order)

        shipment.refresh_from_db()
        last_error = shipment.metadata.get("last_error")
        assert last_error is not None
        assert "Error fill data error" in last_error["error"]
        assert "Recipient_Zipcode" in last_error["request_params"]
        assert last_error["occurred_at"]
        # mint_started_at must be released so the next retry isn't
        # stuck waiting for the 300s TTL.
        assert "mint_started_at" not in shipment.metadata

    def test_a_request_that_never_reached_acs_releases_the_claim(
        self, monkeypatch
    ):
        """A connection never made (``AcsRetryableError``, not its
        unknown-outcome subclass): nothing reached ACS, so the claim is
        released for the retry."""
        from order.enum.status import OrderStatus, PaymentStatus
        from shipping_acs import services

        class _UnreachableClient:
            billing_code = "X"

            def create_voucher(self, params, *, request_id):
                raise AcsRetryableError(
                    alias="ACS_Create_Voucher",
                    error_message="ACS connection error: host unreachable",
                )

        monkeypatch.setattr(services, "AcsClient", _UnreachableClient)
        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(order=order)

        with pytest.raises(AcsRetryableError):
            AcsService.create_voucher_for_order(order)

        shipment.refresh_from_db()
        last_error = shipment.metadata.get("last_error")
        assert last_error is not None
        assert "host unreachable" in last_error["error"]
        assert last_error["request_params"]["Billing_Code"] == "X"
        assert "mint_started_at" not in shipment.metadata
        assert shipment.voucher_request_unknown_at is None

    def test_an_error_the_client_does_not_classify_keeps_the_request_unknown(
        self, monkeypatch
    ):
        """Until #622 this test asserted that ANY client error released
        the claim, so the retry sent a second voucher request. An
        exception the client does not classify escaped after the request
        may have left: the error is recorded and the request has an
        unknown outcome."""
        from order.enum.status import OrderStatus, PaymentStatus
        from shipping_acs import services

        class _ExplodingClient:
            billing_code = "X"

            def create_voucher(self, params, *, request_id):
                raise ConnectionError("ACS host unreachable")

        monkeypatch.setattr(services, "AcsClient", _ExplodingClient)
        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(order=order)

        with pytest.raises(AcsVoucherRequestUnknownError):
            AcsService.create_voucher_for_order(order)

        shipment.refresh_from_db()
        last_error = shipment.metadata.get("last_error")
        assert "ACS host unreachable" in last_error["error"]
        assert last_error["request_params"]["Billing_Code"] == "X"
        assert "mint_started_at" not in shipment.metadata
        assert shipment.voucher_request_unknown_at is not None


# ---------------------------------------------------------------------------
# Payload builder — zipcode/phone flow from order → ACS
# ---------------------------------------------------------------------------


class TestBuildCreateVoucherParamsNormalizes:
    """End-to-end check that the normalizers are wired into the
    outbound ACS payload — guards against a future edit dropping
    them silently."""

    def test_normalizes_zipcode_and_phone_in_outgoing_payload(
        self, acs_client_mock
    ):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            zipcode="848 00",
            phone="+306989424342",
        )
        AcsShipmentFactory(order=order)

        AcsService.create_voucher_for_order(order)

        sent = acs_client_mock.last_create_payload
        assert sent["Recipient_Zipcode"] == "84800"
        assert sent["Recipient_Phone"] == "6989424342"
        assert sent["Recipient_Cell_Phone"] == "6989424342"

    def test_a_missing_country_refuses_rather_than_defaults_to_gr(
        self, acs_client_mock
    ):
        """Order creation always requires a country, so a missing one
        here means pre-migration data (the FK is SET_NULL) — refused,
        never silently shipped as Greek. ACS is Greece-only today, but
        that must never be hardcoded here."""
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            country=None,
            region=None,
        )
        AcsShipmentFactory(order=order)

        with pytest.raises(AcsAPIError) as excinfo:
            AcsService.create_voucher_for_order(order)

        assert str(order.id) in excinfo.value.error_message
        assert acs_client_mock.last_create_payload is None


# ---------------------------------------------------------------------------
# Delivery_Notes — site owner reported on 2026-05-16 that the checkout
# "παρατηρήσεις/σημειώσεις" field was not appearing on the courier
# voucher. The helper lives in shipping.services so BoxNow can reuse
# it; these tests lock both the normalisation and the wiring into
# the ACS payload.
# ---------------------------------------------------------------------------


class TestSanitizeDeliveryNotes:
    def test_collapses_whitespace_runs(self):
        from shipping.services import sanitize_delivery_notes

        assert (
            sanitize_delivery_notes("Ring   twice.\n\n  Leave\twith porter.")
            == "Ring twice. Leave with porter."
        )

    def test_blank_returns_empty(self):
        from shipping.services import sanitize_delivery_notes

        assert sanitize_delivery_notes("") == ""
        assert sanitize_delivery_notes(None) == ""

    def test_truncates_to_500_chars(self):
        from shipping.services import (
            DELIVERY_NOTES_MAX_LEN,
            sanitize_delivery_notes,
        )

        long_note = "α" * 800
        assert len(sanitize_delivery_notes(long_note)) == DELIVERY_NOTES_MAX_LEN


class TestCourierNotes:
    """The address line 2 rides first in the notes, never cut (#641)."""

    def test_the_address_line_comes_first(self):
        from shipping.services import CourierNotes

        assert (
            CourierNotes(
                address_line_2="Διαμ. 3,  2ος   όροφος",
                customer_notes="Χτυπήστε\nδύο φορές.",
            ).sent
            == "Διαμ. 3, 2ος όροφος | Χτυπήστε δύο φορές."
        )

    def test_the_floor_comes_before_the_address_line(self):
        from shipping.services import CourierNotes

        assert (
            CourierNotes(
                floor="2ος όροφος",
                address_line_2="Διαμ. 3",
                customer_notes="Θυρωρός",
            ).sent
            == "2ος όροφος | Διαμ. 3 | Θυρωρός"
        )

    def test_the_floor_and_the_line_are_never_cut(self):
        from shipping.services import (
            DELIVERY_NOTES_MAX_LEN,
            CourierNotes,
        )

        sent = CourierNotes(
            floor="6ος όροφος +",
            address_line_2="β" * 255,
            customer_notes="α" * 800,
        ).sent

        assert len(sent) == DELIVERY_NOTES_MAX_LEN
        assert sent.startswith("6ος όροφος + | " + "β" * 255 + " | ")

    def test_either_alone_is_sent_alone(self):
        from shipping.services import CourierNotes

        assert (
            CourierNotes(address_line_2="Διαμ. 3", customer_notes="").sent
            == "Διαμ. 3"
        )
        assert (
            CourierNotes(address_line_2="", customer_notes="Θυρωρός").sent
            == "Θυρωρός"
        )
        assert CourierNotes(address_line_2="", customer_notes="").sent == ""

    def test_the_customer_note_is_cut_first_to_the_limit(self):
        from shipping.services import (
            DELIVERY_NOTES_MAX_LEN,
            DELIVERY_NOTES_SEPARATOR,
            CourierNotes,
        )

        line = "β" * 255
        sent = CourierNotes(address_line_2=line, customer_notes="α" * 800).sent

        assert len(sent) == DELIVERY_NOTES_MAX_LEN
        assert sent.startswith(line + DELIVERY_NOTES_SEPARATOR)
        assert sent.endswith("α")

    def test_a_note_that_fits_is_kept_whole(self):
        from shipping.services import (
            DELIVERY_NOTES_MAX_LEN,
            DELIVERY_NOTES_SEPARATOR,
            CourierNotes,
        )

        line = "β" * 100
        room = (
            DELIVERY_NOTES_MAX_LEN - len(line) - len(DELIVERY_NOTES_SEPARATOR)
        )
        note = "α" * room

        assert CourierNotes(address_line_2=line, customer_notes=note).sent == (
            line + DELIVERY_NOTES_SEPARATOR + note
        )

    def test_the_customer_part_is_the_note_as_it_was_cut(self):
        """The customer's note as cut for the courier: what reached ACS,
        not a longer note cut again."""
        from shipping.services import DELIVERY_NOTES_SEPARATOR, CourierNotes

        notes = CourierNotes(
            floor="2ος όροφος",
            address_line_2="β" * 120,
            customer_notes="α" * 480,
        )
        sent_note = notes.sent.split(DELIVERY_NOTES_SEPARATOR)[-1]

        assert notes.customer_part == sent_note
        assert len(sent_note) < 480

    def test_the_customer_part_of_a_note_alone_is_what_was_sent(self):
        from shipping.services import CourierNotes

        notes = CourierNotes(address_line_2="", customer_notes="Θυρωρός")

        assert notes.customer_part == notes.sent


class TestDeliveryNotesInPayload:
    def test_customer_notes_lands_in_Delivery_Notes(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            # The floor rides in the notes too; none here.
            floor="",
            customer_notes="Χτυπήστε το κουδούνι 2  φορές.\nΘυρωρός.",
        )
        AcsShipmentFactory(order=order)

        AcsService.create_voucher_for_order(order)

        sent = acs_client_mock.last_create_payload
        assert (
            sent["Delivery_Notes"] == "Χτυπήστε το κουδούνι 2 φορές. Θυρωρός."
        )

    def test_the_address_line_2_rides_ahead_of_the_notes(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            # The floor rides in the notes too; none here.
            floor="",
            address_line_2="Διαμ. 3, 2ος όροφος",
            customer_notes="Θυρωρός.",
        )
        AcsShipmentFactory(order=order)

        AcsService.create_voucher_for_order(order)

        sent = acs_client_mock.last_create_payload
        assert sent["Delivery_Notes"] == "Διαμ. 3, 2ος όροφος | Θυρωρός."
        # ACS's ``Recipient_Address`` is the street alone.
        assert sent["Recipient_Address"] == order.street

    @pytest.mark.parametrize(
        ("floor", "label"),
        [
            ("BASEMENT", "Υπόγειο"),
            ("GROUND_FLOOR", "Ισόγειο"),
            ("FIRST_FLOOR", "1ος όροφος"),
            ("SECOND_FLOOR", "2ος όροφος"),
            ("THIRD_FLOOR", "3ος όροφος"),
            ("FOURTH_FLOOR", "4ος όροφος"),
            ("FIFTH_FLOOR", "5ος όροφος"),
            ("SIXTH_FLOOR_PLUS", "6ος όροφος +"),
        ],
    )
    def test_the_floor_rides_first_in_greek(
        self, acs_client_mock, floor, label
    ):
        """Until ``Recipient_Floor``'s format is known (an ACS stage
        voucher), the floor's label leads the free-text notes, whatever
        the voucher's language."""
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor=floor,
            address_line_2="Διαμ. 3",
            customer_notes="Θυρωρός.",
        )
        AcsShipmentFactory(order=order)

        AcsService.create_voucher_for_order(order)

        sent = acs_client_mock.last_create_payload
        assert sent["Delivery_Notes"] == f"{label} | Διαμ. 3 | Θυρωρός."
        assert "Recipient_Floor" not in sent

    def test_empty_customer_notes_sends_empty_string(self, acs_client_mock):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            # The floor rides in the notes too; none here.
            floor="",
            customer_notes="",
        )
        AcsShipmentFactory(order=order)

        AcsService.create_voucher_for_order(order)
        assert acs_client_mock.last_create_payload["Delivery_Notes"] == ""

    def test_create_request_envelope_persisted_on_success(
        self, acs_client_mock
    ):
        """``metadata['create_request']`` mirrors the operational subset
        of the ACS payload so future "did we send X?" audits don't
        need to re-run the builder. Also locks the PII exclusion —
        recipient name/address/phone/email MUST NOT be on the row."""
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor="",
            customer_notes="Χτυπήστε το κουδούνι 2 φορές.",
        )
        AcsShipmentFactory(order=order)

        result = AcsService.create_voucher_for_order(order)
        # Verify against the DB row, not the in-memory mutation, so a
        # JSONField round-trip regression would be caught.
        result.refresh_from_db()

        envelope = result.metadata["create_request"]
        assert envelope["Delivery_Notes"] == "Χτυπήστε το κουδούνι 2 φορές."
        # Operational routing fields are present (these drove the
        # owner's "wrong COD / wrong locker / wrong country" class
        # of audit too).
        assert "Charge_Type" in envelope
        assert "Weight" in envelope
        assert "Recipient_Country" in envelope
        # PII MUST NOT leak into shipment.metadata — gdpr.py only
        # scrubs Order columns, not shipment JSON.
        for forbidden in (
            "Recipient_Name",
            "Recipient_Address",
            "Recipient_Address_Number",
            "Recipient_Region",
            "Recipient_Phone",
            "Recipient_Cell_Phone",
            "Recipient_Email",
            "Recipient_Zipcode",
        ):
            assert forbidden not in envelope, (
                f"PII leak in create_request envelope: {forbidden}"
            )

    def test_the_audit_copy_holds_no_address_line_2(self, acs_client_mock):
        """The voucher's notes carry the floor and the address line 2; the
        audit copy on ``shipment.metadata`` holds neither, as it holds no
        recipient address. It keeps the customer's note."""
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor="SECOND_FLOOR",
            address_line_2="Διαμ. 3",
            customer_notes="Θυρωρός.",
        )
        AcsShipmentFactory(order=order)

        result = AcsService.create_voucher_for_order(order)
        result.refresh_from_db()

        sent = acs_client_mock.last_create_payload
        assert sent["Delivery_Notes"] == "2ος όροφος | Διαμ. 3 | Θυρωρός."
        envelope = result.metadata["create_request"]
        assert envelope["Delivery_Notes"] == "Θυρωρός."
        assert "Διαμ. 3" not in str(result.metadata)
        assert "όροφος" not in str(result.metadata)

    def test_the_audit_copy_records_the_note_as_it_was_cut(
        self, acs_client_mock
    ):
        """A note cut to make room for the floor and the address line is
        recorded as ACS received it, not cut again for the shorter copy."""
        from order.enum.status import OrderStatus, PaymentStatus
        from shipping.services import DELIVERY_NOTES_SEPARATOR

        line = "β" * 120
        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            floor="SECOND_FLOOR",
            address_line_2=line,
            customer_notes="α" * 480,
        )
        AcsShipmentFactory(order=order)

        result = AcsService.create_voucher_for_order(order)
        result.refresh_from_db()

        sent = acs_client_mock.last_create_payload["Delivery_Notes"]
        recorded = result.metadata["create_request"]["Delivery_Notes"]
        assert recorded == sent.split(DELIVERY_NOTES_SEPARATOR)[-1]
        assert sent.endswith(recorded)
        assert len(recorded) < 480

    def test_a_floor_outside_the_choices_issues_the_voucher(
        self, acs_client_mock
    ):
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            customer_notes="Θυρωρός.",
        )
        from order.models.order import Order

        Order.objects.filter(pk=order.pk).update(floor="ROOF")
        order.refresh_from_db()
        AcsShipmentFactory(order=order)

        AcsService.create_voucher_for_order(order)

        assert acs_client_mock.last_create_payload["Delivery_Notes"] == (
            "Θυρωρός."
        )

    def test_success_clears_stale_last_error(self, acs_client_mock):
        """A retry after a prior failed mint must wipe ``last_error`` so
        ops looking at the row don't mistake a stale error for the
        current state. Mirrors the BoxNow success path."""
        from order.enum.status import OrderStatus, PaymentStatus

        order = courier_cash_order(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(order=order)
        # Seed a stale error from a "prior failed attempt".
        shipment.metadata = {
            "last_error": {
                "occurred_at": "2026-05-17T00:00:00+00:00",
                "error": "Error fill data error",
                "request_params": {"Delivery_Notes": "stale"},
                "response": None,
            }
        }
        shipment.save(update_fields=["metadata"])

        result = AcsService.create_voucher_for_order(order)
        result.refresh_from_db()

        assert "last_error" not in result.metadata
        assert "create_request" in result.metadata
