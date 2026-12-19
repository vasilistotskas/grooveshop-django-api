"""Unit tests for the BoxNow service classes (``shipping_boxnow.services``).

Real DB writes are used where needed (shipment creation, parcel events).
External HTTP calls (BoxNowClient) are always mocked.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.test import override_settings
from django.utils import timezone
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models.order import Order, status_update_reservation_key
from order.signals import order_paid
from product.factories.product import ProductFactory
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
    BoxNowConfigError,
    BoxNowError,
)
from shipping_boxnow.factories import (
    BoxNowLockerFactory,
    BoxNowShipmentFactory,
)
from shipping_boxnow.models import BoxNowLocker, BoxNowParcelEvent
from shipping_boxnow.services.common import is_configured
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from shipping_boxnow.services.labels import BoxNowLabels
from shipping_boxnow.services.lockers import BoxNowLockers
from shipping_boxnow.services.tracking import BoxNowTracking
from tests.utils.orders import carrier_terminal_order

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_BOXNOW_API_RESPONSE = {
    "id": "42224",
    "parcels": [{"id": "9219709201"}],
}


def _mock_client_create_ok():
    """Return a mock BoxNowClient that succeeds on create_delivery_request."""
    mock = MagicMock()
    mock.return_value.create_delivery_request.return_value = (
        _BOXNOW_API_RESPONSE
    )
    return mock


def _build_envelope(
    parcel_id: str,
    event: str,
    message_id: str | None = None,
    event_time: str | None = None,
) -> dict:
    """Build a minimal CloudEvents envelope for apply_webhook_event."""
    if message_id is None:
        message_id = str(uuid.uuid4())
    if event_time is None:
        event_time = timezone.now().isoformat()
    return {
        "specversion": "1.0",
        "type": "gr.boxnow.parcel_event_change",
        "source": "boxnow",
        "subject": parcel_id,
        "id": message_id,
        "time": event_time,
        "datacontenttype": "application/json",
        "datasignature": "ignored",
        "data": {
            "parcelId": parcel_id,
            "parcelState": event,
            "event": event,
            "time": event_time,
            "orderNumber": "ORD-001",
            "eventLocation": {
                "displayName": "Test Locker",
                "postalCode": "11523",
            },
            "customer": {
                "name": "John Doe",
                "email": "j@test.com",
                "phone": "+302100000000",
            },
        },
    }


# ---------------------------------------------------------------------------
# create_shipment_for_order
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.usefixtures("boxnow_configured_tenant")
class TestCreateShipmentForOrder:
    def test_success_sets_ids_on_shipment_and_order(self):
        """After a successful API call, IDs are persisted on shipment and order."""
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        )
        BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        with patch(
            "shipping_boxnow.client.BoxNowClient",
            _mock_client_create_ok(),
        ):
            result = BoxNowShipmentCreation.create_shipment_for_order(order)

        result.refresh_from_db()
        assert result.delivery_request_id == "42224"
        assert result.parcel_id == "9219709201"
        assert result.parcel_state == BoxNowParcelState.NEW

        order.refresh_from_db()
        assert order.tracking_number == "9219709201"
        assert order.shipping_carrier == "boxnow"

    def test_cod_collects_amount_due_not_pre_discount_total(self):
        """COD ``amountToBeCollected`` must equal ``amount_due`` (order
        total minus redeemed loyalty discount), NOT ``total_price``
        (pre-discount). Regression: a discounted COD order previously
        overcharged the customer at the locker by the discount amount
        and disagreed with ``invoiceValue`` (already amount_due)."""
        order = carrier_terminal_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.PENDING,
            shipping_price=Money("0.00", settings.DEFAULT_CURRENCY),
            payment_method_fee=Money("0.00", settings.DEFAULT_CURRENCY),
        )
        order.items.all().delete()
        order.items.create(
            product=ProductFactory(stock=10, num_images=0, num_reviews=0),
            price=Money("50.00", settings.DEFAULT_CURRENCY),
            quantity=1,
        )
        # Loyalty discount: the order lists €50 but the customer only
        # owes €40 at the locker.
        order.amount_due = Money("40.00", settings.DEFAULT_CURRENCY)
        order.save(update_fields=["amount_due", "amount_due_currency"])
        assert order.total_price == Money("50.00", settings.DEFAULT_CURRENCY)

        BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            payment_mode="cod",
            amount_to_be_collected=Money("0.00", settings.DEFAULT_CURRENCY),
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        mock_cls = _mock_client_create_ok()
        with patch("shipping_boxnow.client.BoxNowClient", mock_cls):
            result = BoxNowShipmentCreation.create_shipment_for_order(order)

        sent = mock_cls.return_value.create_delivery_request.call_args[0][0]
        assert sent["amountToBeCollected"] == "40.00"
        assert sent["invoiceValue"] == "40.00"

        result.refresh_from_db()
        assert result.amount_to_be_collected == Money(
            "40.00", settings.DEFAULT_CURRENCY
        )

    def test_an_edit_committed_while_the_mint_waited_is_what_is_sent(self):
        """The request is built from the order under the lock, not from the
        copy the caller read before waiting for it (#1105)."""
        order = carrier_terminal_order(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            customer_notes="Old note",
        )
        BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )
        stale = Order.objects.get(pk=order.pk)
        Order.objects.filter(pk=order.pk).update(customer_notes="New note")

        mock_cls = _mock_client_create_ok()
        with patch("shipping_boxnow.client.BoxNowClient", mock_cls):
            BoxNowShipmentCreation.create_shipment_for_order(stale)

        sent = mock_cls.return_value.create_delivery_request.call_args[0][0]
        assert sent["description"] == "New note"

    def test_idempotent_when_delivery_request_already_set(self):
        """Second call returns existing shipment without calling BoxNow API."""
        order = OrderFactory(status=OrderStatus.PROCESSING)
        BoxNowShipmentFactory(
            order=order,
            delivery_request_id="42224",
            parcel_id="9219709201",
            parcel_state=BoxNowParcelState.NEW,
        )

        mock_client_cls = MagicMock()
        with patch("shipping_boxnow.client.BoxNowClient", mock_client_cls):
            result = BoxNowShipmentCreation.create_shipment_for_order(order)

        # Client should never be instantiated when idempotency guard fires.
        mock_client_cls.assert_not_called()
        assert result.delivery_request_id == "42224"

    def test_propagates_boxnow_api_error(self):
        """BoxNowAPIError from the client bubbles up to the caller."""
        order = carrier_terminal_order(status=OrderStatus.PROCESSING)
        BoxNowShipmentFactory(
            order=order,
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        api_error = BoxNowAPIError(
            400, code="P402", message="Invalid destination"
        )
        mock_client = MagicMock()
        mock_client.return_value.create_delivery_request.side_effect = api_error

        with (
            patch("shipping_boxnow.client.BoxNowClient", mock_client),
            pytest.raises(BoxNowAPIError) as exc_info,
        ):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        assert exc_info.value.code == "P402"

    def test_customer_notes_flow_to_boxnow_description(self):
        """``Order.customer_notes`` must land on
        ``deliveryRequest.description`` so the partner portal /
        downstream BoxNow tooling sees the customer's note.

        Site owner reported on 2026-05-16 that checkout
        παρατηρήσεις/σημειώσεις never made it to the courier; this
        locks the wiring."""
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            customer_notes="Αφήστε το στη θυρωρό  παρακαλώ.\nΕυχαριστώ!",
        )
        BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        mock_cls = _mock_client_create_ok()
        with patch("shipping_boxnow.client.BoxNowClient", mock_cls):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        sent = mock_cls.return_value.create_delivery_request.call_args[0][0]
        assert (
            sent["description"] == "Αφήστε το στη θυρωρό παρακαλώ. Ευχαριστώ!"
        )

    def test_empty_customer_notes_sends_empty_description(self):
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            customer_notes="",
        )
        BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        mock_cls = _mock_client_create_ok()
        with patch("shipping_boxnow.client.BoxNowClient", mock_cls):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        sent = mock_cls.return_value.create_delivery_request.call_args[0][0]
        assert sent["description"] == ""

    def test_create_request_envelope_persisted_on_success(self):
        """``metadata['create_request']`` mirrors the operational subset
        of the BoxNow deliveryRequest so future "did we send X?"
        audits don't need to re-run the builder. Also locks the PII
        exclusion — destination contact fields MUST NOT leak."""
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            customer_notes="Αφήστε στον θυρωρό.",
        )
        BoxNowShipmentFactory(
            order=order,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        mock_cls = _mock_client_create_ok()
        with patch("shipping_boxnow.client.BoxNowClient", mock_cls):
            result = BoxNowShipmentCreation.create_shipment_for_order(order)
        # Verify against the DB row, not the in-memory mutation, so a
        # JSONField round-trip regression would be caught.
        result.refresh_from_db()

        envelope = result.metadata["create_request"]
        assert envelope["description"] == "Αφήστε στον θυρωρό."
        # Operational routing fields are present.
        assert envelope["paymentMode"]
        assert envelope["items"]
        # ``destination`` is nested — same camelCase shape as the
        # outgoing BoxNow payload, but stripped of contact PII.
        assert envelope["destination"] == {"locationId": "4"}
        # PII MUST NOT leak — the inner destination dict in the
        # actual payload carries contactName / contactNumber /
        # contactEmail. The envelope must mirror ONLY the locationId.
        assert set(envelope["destination"].keys()) == {"locationId"}
        assert "origin" not in envelope


# ---------------------------------------------------------------------------
# apply_webhook_event
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestApplyWebhookEvent:
    def test_creates_parcel_event_and_updates_shipment_state(self):
        """apply_webhook_event creates a BoxNowParcelEvent and updates state."""
        shipment = BoxNowShipmentFactory(with_parcel=True)
        envelope = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="in-depot",
        )

        event = BoxNowTracking.apply_webhook_event(envelope)

        assert event is not None
        assert event.event_type == BoxNowParcelState.IN_DEPOT
        assert event.shipment_id == shipment.pk

        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.IN_DEPOT
        assert shipment.last_event_at is not None

    def test_idempotent_via_message_id(self):
        """Sending the same envelope twice creates only one ParcelEvent."""
        shipment = BoxNowShipmentFactory(with_parcel=True)
        message_id = "idempotency-test-msg"
        envelope = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="in-depot",
            message_id=message_id,
        )

        result_1 = BoxNowTracking.apply_webhook_event(envelope)
        result_2 = BoxNowTracking.apply_webhook_event(envelope)

        assert result_1 is not None
        assert result_2 is None  # second call is a no-op

        count = BoxNowParcelEvent.objects.filter(
            webhook_message_id=message_id
        ).count()
        assert count == 1

    @pytest.mark.parametrize(("age_days", "applied"), [(89, True), (91, False)])
    def test_an_event_older_than_the_replay_window_is_ignored(
        self, age_days, applied
    ):
        """The signed ``data.time`` bounds replay, whatever rows survive."""
        shipment = BoxNowShipmentFactory(with_parcel=True)
        envelope = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="in-depot",
            event_time=(timezone.now() - timedelta(days=age_days)).isoformat(),
        )

        with override_settings(BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS=90):
            result = BoxNowTracking.apply_webhook_event(envelope)

        assert (result is not None) is applied
        assert BoxNowParcelEvent.objects.count() == int(applied)

    def test_the_replay_window_must_end_before_the_guard_rows_are_swept(self):
        env = {
            **os.environ,
            "BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS": "730",
            "CARRIER_TRACKING_EVENT_RETENTION_DAYS": "730",
        }

        run = subprocess.run(
            [sys.executable, "-c", "import settings"],
            cwd=settings.SRC_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert run.returncode != 0
        assert "BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS" in run.stderr

    def test_stores_and_dedupes_on_data_fingerprint(self):
        """The signed-data fingerprint is stored, and a replay of the same
        signed content under a NEW message_id is deduped via it — the HMAC
        covers only ``data``, so the envelope ``id`` is forgeable."""
        shipment = BoxNowShipmentFactory(with_parcel=True)
        fingerprint = "a" * 64

        first = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="in-depot",
            message_id="msg-original",
        )
        first["_data_fingerprint"] = fingerprint

        result_1 = BoxNowTracking.apply_webhook_event(first)
        assert result_1 is not None
        assert result_1.data_fingerprint == fingerprint

        # Replay: identical signed content resubmitted under a fresh
        # (forged) id — must be rejected via the fingerprint even though
        # the message_id is new.
        replay = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="in-depot",
            message_id="msg-forged-replay",
        )
        replay["_data_fingerprint"] = fingerprint

        result_2 = BoxNowTracking.apply_webhook_event(replay)
        assert result_2 is None

        assert (
            BoxNowParcelEvent.objects.filter(
                data_fingerprint=fingerprint
            ).count()
            == 1
        )

    def test_handles_unknown_event_type_gracefully(self):
        """An unrecognised event string is stored without raising."""
        shipment = BoxNowShipmentFactory(with_parcel=True)
        envelope = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="mystery-event-xyz",
        )
        # Must not raise even for unknown event. Return value may be None
        # (no shipment state update) or a ParcelEvent with a raw string in
        # event_type — either is acceptable; the test just asserts no
        # exception escapes.
        BoxNowTracking.apply_webhook_event(envelope)

    def test_returns_none_for_unknown_parcel_id(self):
        """Webhook for a parcel_id we've never seen returns None, no error."""
        envelope = _build_envelope(
            parcel_id="0000000000",
            event="new",
        )
        result = BoxNowTracking.apply_webhook_event(envelope)
        assert result is None

    def test_final_destination_transitions_order_to_shipped(self):
        """final-destination event advances order status to SHIPPED."""
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = BoxNowShipmentFactory(
            order=order,
            with_parcel=True,
            parcel_state=BoxNowParcelState.IN_DEPOT,
        )

        # Patch the arrival notification task .delay so the eagerly-executed
        # task body (email template + DB) does not run and fail in unit tests.
        # The import inside apply_webhook_event is local, so we patch the
        # task object on the tasks module directly.
        with patch(
            "shipping_boxnow.tasks.boxnow_send_arrival_notification.delay"
        ):
            envelope = _build_envelope(
                parcel_id=shipment.parcel_id,
                event="final-destination",
            )
            BoxNowTracking.apply_webhook_event(envelope)

        order.refresh_from_db()
        assert order.status == OrderStatus.SHIPPED

    def test_delivered_transitions_order_to_completed_when_paid(self):
        """delivered event advances an already-paid order through DELIVERED
        and on to COMPLETED (PR #2 G — auto-advance via
        OrderLifecycleService.maybe_advance_to_completed)."""
        order = OrderFactory(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = BoxNowShipmentFactory(
            order=order,
            with_parcel=True,
            parcel_state=BoxNowParcelState.FINAL_DESTINATION,
        )

        envelope = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="delivered",
        )
        BoxNowTracking.apply_webhook_event(envelope)

        order.refresh_from_db()
        assert order.status == OrderStatus.COMPLETED

    def test_delivered_pauses_at_delivered_when_payment_pending(self):
        """A COD-style order with payment_status=PENDING stops at
        DELIVERED — the COMPLETED auto-advance is gated on payment."""
        order = OrderFactory(
            status=OrderStatus.SHIPPED,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = BoxNowShipmentFactory(
            order=order,
            with_parcel=True,
            parcel_state=BoxNowParcelState.FINAL_DESTINATION,
        )

        envelope = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="delivered",
        )
        BoxNowTracking.apply_webhook_event(envelope)

        order.refresh_from_db()
        assert order.status == OrderStatus.DELIVERED

    def test_delivered_walks_through_shipped_when_processing(self):
        """BoxNow can drop the intermediate final_destination webhook
        when the customer picks up immediately, jumping straight from
        a PROCESSING order to delivered. The state machine requires
        SHIPPED first — walk the missing step. Mirrors the ACS gap
        fix; same regression class as prod order 73."""
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = BoxNowShipmentFactory(
            order=order,
            with_parcel=True,
            parcel_state=BoxNowParcelState.IN_DEPOT,
        )

        envelope = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="delivered",
        )
        BoxNowTracking.apply_webhook_event(envelope)

        order.refresh_from_db()
        # Paid → DELIVERED auto-advances to COMPLETED.
        assert order.status == OrderStatus.COMPLETED

    def test_returned_walks_through_shipped_when_processing(self):
        """A returned-family event can arrive while the order still
        sits at PROCESSING (missed final_destination webhook). The
        state machine requires SHIPPED first — walk the missing step,
        customer-silently, then land RETURNED. Mirrors the ACS fix for
        prod orders 179 & 189 (2026-07)."""
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = BoxNowShipmentFactory(
            order=order,
            with_parcel=True,
            parcel_state=BoxNowParcelState.IN_DEPOT,
        )

        envelope = _build_envelope(
            parcel_id=shipment.parcel_id,
            event="returned",
        )
        BoxNowTracking.apply_webhook_event(envelope)

        order.refresh_from_db()
        assert order.status == OrderStatus.RETURNED

        # The bridge's SHIPPED hop is customer-silent; RETURNED itself
        # notifies normally.
        meta = order.metadata or {}
        shipped_email_flag = status_update_reservation_key(
            order.id, OrderStatus.SHIPPED.value
        )
        assert meta.get(shipped_email_flag) is True
        assert (
            meta.get(f"suppress_status_ws_{OrderStatus.SHIPPED.value}") is True
        )
        assert (
            meta.get(f"suppress_status_ws_{OrderStatus.RETURNED.value}") is None
        )


class TestFetchLabelBytes:
    @pytest.mark.parametrize("parcel_id", [None, ""])
    def test_a_shipment_with_no_parcel_id_is_refused(self, parcel_id):
        """Before BoxNow assigns the parcel there is no label: neither
        the cache nor BoxNow is asked for one under an empty id."""
        shipment = BoxNowShipmentFactory.build(order=None, parcel_id=parcel_id)

        with (
            patch("shipping_boxnow.client.BoxNowClient") as client,
            patch(
                "shipping_boxnow.services.labels.django_cache.cache"
            ) as label_cache,
            pytest.raises(BoxNowError, match="before the parcel is created"),
        ):
            BoxNowLabels.fetch_label_bytes(shipment)

        label_cache.get.assert_not_called()
        client.assert_not_called()


# ---------------------------------------------------------------------------
# sync_lockers
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSyncLockers:
    def test_creates_new_and_counts_an_absence_of_a_stale_locker(self):
        """sync_lockers creates new rows and counts the absence of a row
        the partner did not return, without withdrawing it yet."""
        # Pre-create lockers: 'a' (will be updated) and 'c' (will be stale).
        BoxNowLockerFactory(external_id="a", is_active=True)
        BoxNowLockerFactory(external_id="c", is_active=True)

        api_destinations = [
            {
                "id": "a",
                "locationType": "apm",
                "name": "Locker A updated",
                "title": "A",
                "lat": "37.9750",
                "lng": "23.7350",
                # Address fields are TOP-LEVEL on the real BoxNow
                # payload, not nested under "address" — see
                # ``_locker_defaults_from_dest``'s docstring.
                "addressLine1": "Addr A",
                "postalCode": "11521",
                "country": "GR",
            },
            {
                "id": "b",
                "locationType": "apm",
                "name": "Locker B new",
                "title": "B",
                "lat": "37.9810",
                "lng": "23.7300",
                "addressLine1": "Addr B",
                "postalCode": "11522",
                "country": "GR",
            },
        ]

        mock_client = MagicMock()
        mock_client.return_value.list_destinations.return_value = (
            api_destinations
        )

        with patch("shipping_boxnow.client.BoxNowClient", mock_client):
            stats = BoxNowLockers.sync_lockers()

        assert BoxNowLocker.objects.filter(
            external_id="a", is_active=True
        ).exists()
        assert BoxNowLocker.objects.filter(
            external_id="b", is_active=True
        ).exists()
        assert BoxNowLocker.objects.filter(
            external_id="c", is_active=True, consecutive_absent_syncs=1
        ).exists()

        assert stats["created"] == 1  # 'b'
        assert stats["updated"] == 1  # 'a'
        assert stats["deactivated"] == 0  # 'c' is absent once


# ---------------------------------------------------------------------------
# COD paid-on-delivery
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCodPaidOnDelivery:
    """BoxNow COD is collected at the locker terminal before the
    compartment opens — a ``delivered`` parcel event is proof of
    payment (no payout-reconcile step exists in the BoxNow API)."""

    def test_delivered_cod_parcel_marks_order_paid_and_completes(self):
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = BoxNowShipmentFactory(
            order=order, with_parcel=True, payment_mode="cod"
        )

        fired: list[int] = []

        def _listener(sender, order, **kwargs):
            fired.append(order.id)

        order_paid.connect(_listener, dispatch_uid="test.boxnow_cod_paid")
        try:
            BoxNowTracking.apply_webhook_event(
                _build_envelope(parcel_id=shipment.parcel_id, event="delivered")
            )
        finally:
            order_paid.disconnect(dispatch_uid="test.boxnow_cod_paid")

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert order.status == OrderStatus.COMPLETED
        assert fired == [order.id]

    def test_delivered_prepaid_parcel_does_not_touch_payment(self):
        """An unpaid PREPAID (online) order delivered by BoxNow must
        NOT be marked paid — only the payment webhook may do that."""
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = BoxNowShipmentFactory(
            order=order, with_parcel=True, payment_mode="prepaid"
        )

        BoxNowTracking.apply_webhook_event(
            _build_envelope(parcel_id=shipment.parcel_id, event="delivered")
        )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING
        assert order.status == OrderStatus.DELIVERED

    def test_delivered_cod_parcel_idempotent_when_already_paid(self):
        order = OrderFactory(
            status=OrderStatus.DELIVERED,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = BoxNowShipmentFactory(
            order=order, with_parcel=True, payment_mode="cod"
        )

        fired: list[int] = []

        def _listener(sender, order, **kwargs):
            fired.append(order.id)

        order_paid.connect(_listener, dispatch_uid="test.boxnow_no_refire")
        try:
            BoxNowTracking.apply_webhook_event(
                _build_envelope(parcel_id=shipment.parcel_id, event="delivered")
            )
        finally:
            order_paid.disconnect(dispatch_uid="test.boxnow_no_refire")

        assert fired == []


# ---------------------------------------------------------------------------
# Store fields: empty means off, never a made-up value
# ---------------------------------------------------------------------------


def _paid_order_with_shipment():
    order = OrderFactory(
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.COMPLETED,
    )
    BoxNowShipmentFactory(
        order=order,
        locker_external_id="4",
        parcel_state=BoxNowParcelState.PENDING_CREATION,
    )
    return order


@pytest.mark.django_db
class TestEmptyStoreFieldsTurnBoxNowOff:
    @pytest.mark.parametrize("field", ["box_now_warehouse_id"])
    def test_is_configured_needs_every_field(
        self, boxnow_configured_tenant, field
    ):
        assert is_configured()

        setattr(boxnow_configured_tenant, field, "")

        assert not is_configured()

    @pytest.mark.parametrize("field", ["box_now_warehouse_id"])
    def test_no_parcel_is_created_with_a_field_missing(
        self, boxnow_configured_tenant, field
    ):
        order = _paid_order_with_shipment()
        setattr(boxnow_configured_tenant, field, "")
        client = _mock_client_create_ok()

        with (
            patch("shipping_boxnow.client.BoxNowClient", client),
            pytest.raises(BoxNowConfigError, match=field),
        ):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        client.return_value.create_delivery_request.assert_not_called()
        shipment = order.boxnow_shipment
        shipment.refresh_from_db()
        # No claim left behind: the store can fix the field and retry.
        assert "mint_started_at" not in (shipment.metadata or {})

    def test_the_origin_is_the_stores_own_values(
        self, boxnow_configured_tenant
    ):
        boxnow_configured_tenant.box_now_warehouse_id = "WH-77"
        boxnow_configured_tenant.box_now_notify_phone = "+306911111111"
        order = _paid_order_with_shipment()
        client = _mock_client_create_ok()

        with patch("shipping_boxnow.client.BoxNowClient", client):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        origin = client.return_value.create_delivery_request.call_args.args[0][
            "origin"
        ]
        assert origin["locationId"] == "WH-77"
        assert origin["contactNumber"] == "+306911111111"

    def test_a_store_without_a_phone_still_ships_and_sends_none(
        self, boxnow_configured_tenant
    ):
        """BoxNow's manual (§4.4) asks for the sender's name only."""
        boxnow_configured_tenant.box_now_notify_phone = ""
        order = _paid_order_with_shipment()
        client = _mock_client_create_ok()

        assert is_configured()
        with patch("shipping_boxnow.client.BoxNowClient", client):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        origin = client.return_value.create_delivery_request.call_args.args[0][
            "origin"
        ]
        assert "contactNumber" not in origin
        assert origin["locationId"]


# ---------------------------------------------------------------------------
# Reissue after a cancelled parcel
# ---------------------------------------------------------------------------
