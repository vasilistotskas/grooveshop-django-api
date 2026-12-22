"""The ACS tracking poll and the order statuses it drives."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import status_update_reservation_key
from shipping_acs import client as acs_client
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment, AcsTrackingEvent
from shipping_acs.services.tracking import AcsTracking
from tests.utils.orders import courier_cash_order

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# poll_shipment_tracking
# ---------------------------------------------------------------------------


class TestPollShipmentTracking:
    def test_inserts_event_with_fingerprint(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
        )

        result = AcsTracking.poll_shipment_tracking(shipment)
        assert result.shipment_state == AcsShipmentState.OUT_FOR_DELIVERY
        assert result.last_polled_at is not None
        assert AcsTrackingEvent.objects.filter(shipment=shipment).count() == 1

    def test_idempotent_on_repoll(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
        )

        AcsTracking.poll_shipment_tracking(shipment)
        AcsTracking.poll_shipment_tracking(shipment)

        assert AcsTrackingEvent.objects.filter(shipment=shipment).count() == 1

    def test_a_known_voucher_is_polled_again_next_run(self, acs_client_mock):
        shipment = AcsShipmentFactory(
            with_voucher=True,
            tracking_unknown_since=timezone.now() - timedelta(hours=30),
        )

        result = AcsTracking.poll_shipment_tracking(shipment)

        result.refresh_from_db()
        assert result.tracking_unknown_since is None
        assert result.next_poll_at == result.last_polled_at + timedelta(
            minutes=15
        )

    def test_an_unknown_voucher_backs_off_from_its_first_unknown_answer(
        self, monkeypatch
    ):

        class _UnknownVoucherClient:
            def tracking_summary(self, voucher_no):
                return {}

            def tracking_details(self, voucher_no):
                return []

        monkeypatch.setattr(acs_client, "AcsClient", _UnknownVoucherClient)
        shipment = AcsShipmentFactory(
            with_voucher=True, shipment_state=AcsShipmentState.NEW
        )

        first = AcsTracking.poll_shipment_tracking(shipment)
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
        later = AcsTracking.poll_shipment_tracking(shipment)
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

    monkeypatch.setattr(acs_client, "AcsClient", _DeliveredClient)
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

        order = courier_cash_order(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998888",
            shipment_state=AcsShipmentState.OUT_FOR_DELIVERY,
        )

        AcsTracking.poll_shipment_tracking(shipment)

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

        order = courier_cash_order(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.COMPLETED,
        )
        AcsShipmentFactory(
            order=order,
            voucher_no="9999998891",
            shipment_state=AcsShipmentState.OUT_FOR_DELIVERY,
        )

        AcsTracking.poll_shipment_tracking(order.acs_shipment)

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

        order = courier_cash_order(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998889",
            shipment_state=AcsShipmentState.OUT_FOR_DELIVERY,
        )

        AcsTracking.poll_shipment_tracking(shipment)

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

        order = courier_cash_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998892",
            shipment_state=AcsShipmentState.IN_TRANSIT,
        )

        AcsTracking.poll_shipment_tracking(shipment)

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

        order = courier_cash_order(
            status=OrderStatus.COMPLETED,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998890",
            shipment_state=AcsShipmentState.DELIVERED,
        )

        AcsTracking.poll_shipment_tracking(shipment)

        order.refresh_from_db()
        # DELIVERED → COMPLETED is forward, so the previously-COMPLETED
        # order stays COMPLETED. Crucially, we never see backward moves
        # to DELIVERED or any earlier state.
        assert order.status == OrderStatus.COMPLETED


def _acs_client_with_tracking(monkeypatch, *, summary, details):
    """A poll-only client double answering with the given ACS payloads."""

    class _Client:
        def tracking_summary(self, voucher_no):
            return dict(summary)

        def tracking_details(self, voucher_no):
            return [dict(row) for row in details]

    monkeypatch.setattr(acs_client, "AcsClient", _Client)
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

        AcsTracking.poll_shipment_tracking(shipment)

        shipment.refresh_from_db()
        order.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.ATTEMPTED
        assert order.status == OrderStatus.SHIPPED

    def test_a_pickup_scan_lifts_new_to_in_transit(self, monkeypatch):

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

        AcsTracking.poll_shipment_tracking(shipment)

        shipment.refresh_from_db()
        order.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.IN_TRANSIT
        assert order.status == OrderStatus.SHIPPED

    def test_a_parcel_turned_around_ships_the_order_without_a_word(
        self, monkeypatch
    ):
        """Seen first on its way back (``returned_flag`` alone): the order
        catches up to SHIPPED, and the customer is not told that a parcel
        coming back is on its way to them."""
        _acs_client_with_tracking(
            monkeypatch,
            summary=_AMBIGUOUS_SUMMARY | {"returned_flag": 1},
            details=[
                {
                    "checkpoint_date_time": "2026-09-14T13:31:00",
                    "checkpoint_action": "ΠΑΡΑΛΑΒΗ ΑΠΟ ΑΠΟΣΤΟΛΕΑ",
                    "checkpoint_location": "ΜΑΡΟΥΣΙ",
                    "checkpoint_notes": "",
                },
            ],
        )
        order = courier_cash_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9806718074",
            shipment_state=AcsShipmentState.NEW,
        )

        with patch(
            "shipping_acs.services.order_status.OrderLifecycleService."
            "update_order_status"
        ) as update:
            AcsTracking.poll_shipment_tracking(shipment)

        update.assert_called_once_with(
            shipment.order, "SHIPPED", silent_for_customer=True
        )

    def test_print_checkpoints_alone_keep_the_parcel_new(self, monkeypatch):
        """Prod order 83: label and pickup-list printed, never handed
        over, 121 days later still exactly these two checkpoints."""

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

        AcsTracking.poll_shipment_tracking(shipment)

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

        AcsTracking.poll_shipment_tracking(shipment)
        AcsTracking.poll_shipment_tracking(shipment)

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

    monkeypatch.setattr(acs_client, "AcsClient", _ReturnedClient)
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

        order = courier_cash_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998893",
            shipment_state=AcsShipmentState.IN_TRANSIT,
        )

        AcsTracking.poll_shipment_tracking(shipment)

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

        order = courier_cash_order(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="9999998894",
            shipment_state=AcsShipmentState.OUT_FOR_DELIVERY,
        )

        AcsTracking.poll_shipment_tracking(shipment)

        order.refresh_from_db()
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.RETURNED
        assert order.status == OrderStatus.RETURNED
        # No bridge ran — SHIPPED notifications were never suppressed.
        meta = order.metadata or {}
        assert (
            meta.get(f"suppress_status_ws_{OrderStatus.SHIPPED.value}") is None
        )
