"""Cancelling a BoxNow shipment, and replacing a cancelled parcel."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from shipping.interfaces import get_provider
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
)
from shipping_boxnow.factories import (
    BoxNowShipmentFactory,
)
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.services.claims import BoxNowMintClaims
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from tests.unit.shipping_boxnow.test_service import _mock_client_create_ok


@pytest.mark.django_db
class TestCancelShipment:
    def test_cancel_when_new_succeeds(self):
        """cancel_shipment succeeds when parcel_state is NEW."""
        shipment = BoxNowShipmentFactory(
            with_parcel=True,
            parcel_state=BoxNowParcelState.NEW,
        )

        mock_client = MagicMock()
        with patch("shipping_boxnow.client.BoxNowClient", mock_client):
            BoxNowCancellation.cancel_shipment(
                shipment, reason="Customer request"
            )

        mock_client.return_value.cancel_parcel.assert_called_once_with(
            shipment.parcel_id
        )
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.cancel_requested_at is not None

    @pytest.mark.parametrize(
        ("age", "cleared"),
        [
            pytest.param(
                timedelta(seconds=BoxNowMintClaims._MINT_CLAIM_TTL_SECONDS + 1),
                True,
                id="a-claim-past-its-ttl-is-cleared",
            ),
            pytest.param(
                timedelta(seconds=1),
                False,
                id="a-claim-inside-its-ttl-is-kept",
            ),
        ],
    )
    def test_a_cancel_clears_only_a_mint_claim_nobody_holds(self, age, cleared):
        stamp = (timezone.now() - age).isoformat()
        shipment = BoxNowShipmentFactory(
            with_parcel=True,
            parcel_state=BoxNowParcelState.NEW,
            metadata={"mint_started_at": stamp},
        )

        with patch("shipping_boxnow.client.BoxNowClient", MagicMock()):
            BoxNowCancellation.cancel_shipment(shipment, reason="staff")

        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        # The key stays: ``creation_attempted`` reads that a creation was.
        assert shipment.metadata["mint_started_at"] == (
            None if cleared else stamp
        )

    def test_cancel_on_delivered_raises_p420(self):
        """cancel_shipment raises BoxNowAPIError(P420) for terminal state."""
        shipment = BoxNowShipmentFactory(
            with_parcel=True,
            parcel_state=BoxNowParcelState.DELIVERED,
        )

        mock_client = MagicMock()
        with (
            patch("shipping_boxnow.client.BoxNowClient", mock_client),
            pytest.raises(BoxNowAPIError) as exc_info,
        ):
            BoxNowCancellation.cancel_shipment(shipment)

        assert exc_info.value.code == "P420"
        mock_client.return_value.cancel_parcel.assert_not_called()

    def test_cancel_when_already_canceled_is_a_no_op(self):
        """A retry after a cancel that stopped half way (the parcel is
        canceled, the caller never finished) must not read CANCELED as
        "past NEW" and refuse."""
        shipment = BoxNowShipmentFactory(
            with_parcel=True,
            parcel_state=BoxNowParcelState.CANCELED,
        )

        mock_client = MagicMock()
        with patch("shipping_boxnow.client.BoxNowClient", mock_client):
            BoxNowCancellation.cancel_shipment(shipment, reason="retry")

        mock_client.return_value.cancel_parcel.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED

    def test_cancel_pending_creation_marks_local_without_api_call(self):
        """The canonical case revealed by prod order 76 (2026-05-21):
        an unpaid online BoxNow order sits at ``parcel_state =
        PENDING_CREATION`` (no mint ever ran because no payment
        webhook fired). An admin form-save cancel should short-circuit
        to a local-only cancel — nothing was ever created at BoxNow,
        so there is nothing to cancel remotely. Previously the state
        guard fired first and recorded a confusing
        ``BoxNow API 409 [P420]`` error on the order metadata."""
        shipment = BoxNowShipmentFactory(
            parcel_id=None,
            delivery_request_id=None,
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        mock_client = MagicMock()
        with patch("shipping_boxnow.client.BoxNowClient", mock_client):
            BoxNowCancellation.cancel_shipment(
                shipment, reason="admin status change"
            )

        # No API call attempted — nothing at BoxNow to cancel.
        mock_client.return_value.cancel_parcel.assert_not_called()

        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.cancel_requested_at is not None
        cancellations = (shipment.metadata or {}).get("cancellations") or []
        assert len(cancellations) == 1
        assert cancellations[0]["reason"] == "admin status change"
        assert "no parcel_id" in cancellations[0]["note"]

    def test_a_repeat_cancel_of_a_never_sent_shipment_changes_nothing(self):
        """BoxNow: "Canceling a canceled parcel has no effect" (API Manual
        v7.2, §3.7, p. 15). A shipment BoxNow never received is canceled
        the same way: the second cancel kept moving ``cancel_requested_at``
        and logged the cancellation twice (#599)."""
        shipment = BoxNowShipmentFactory(
            parcel_id=None,
            delivery_request_id=None,
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )
        with patch("shipping_boxnow.client.BoxNowClient", MagicMock()):
            BoxNowCancellation.cancel_shipment(shipment, reason="first")
        shipment.refresh_from_db()
        canceled_at = shipment.cancel_requested_at
        metadata = shipment.metadata

        mock_client = MagicMock()
        with patch("shipping_boxnow.client.BoxNowClient", mock_client):
            BoxNowCancellation.cancel_shipment(shipment, reason="second")

        mock_client.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.cancel_requested_at == canceled_at
        assert shipment.metadata == metadata
        assert len(shipment.metadata["cancellations"]) == 1

    def test_cancel_new_without_parcel_id_marks_local(self):
        """Defence-in-depth: a (theoretically impossible) NEW state
        with ``parcel_id=None`` — would happen if Phase 3 of
        ``create_shipment_for_order`` crashed between the API success
        and the local persist. We still short-circuit to a local cancel
        because there is no carrier-side parcel to address."""
        shipment = BoxNowShipmentFactory(
            parcel_id=None,
            delivery_request_id=None,
            parcel_state=BoxNowParcelState.NEW,
        )

        mock_client = MagicMock()
        with patch("shipping_boxnow.client.BoxNowClient", mock_client):
            BoxNowCancellation.cancel_shipment(
                shipment, reason="manual cleanup"
            )

        mock_client.return_value.cancel_parcel.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED


@pytest.mark.django_db
class TestCanCancelShipment:
    """The one local rule ``cancel_shipment`` applies before it calls
    BoxNow and the order's ``canBeCanceled`` reads."""

    @pytest.mark.parametrize(
        ("parcel_state", "expected"),
        [
            (BoxNowParcelState.NEW, True),
            (BoxNowParcelState.CANCELED, True),
            (BoxNowParcelState.IN_DEPOT, False),
            (BoxNowParcelState.FINAL_DESTINATION, False),
            (BoxNowParcelState.ACCEPTED_TO_LOCKER, False),
            (BoxNowParcelState.DELIVERED, False),
        ],
    )
    def test_follows_the_parcel_state(self, parcel_state, expected):
        shipment = BoxNowShipmentFactory(
            with_parcel=True, parcel_state=parcel_state
        )

        assert BoxNowCancellation.can_cancel_shipment(shipment) is expected

    def test_a_shipment_that_never_reached_boxnow_can_always_cancel(self):
        shipment = BoxNowShipmentFactory(
            parcel_id=None,
            delivery_request_id=None,
            parcel_state=BoxNowParcelState.PENDING_CREATION,
        )

        assert BoxNowCancellation.can_cancel_shipment(shipment) is True

    def test_the_carrier_adapter_answers_with_the_same_rule(self):
        shipment = BoxNowShipmentFactory(
            with_parcel=True, parcel_state=BoxNowParcelState.IN_DEPOT
        )

        assert get_provider("boxnow").can_cancel_shipment(shipment) is False


@pytest.mark.django_db
class TestReissueACancelledParcel:
    def test_a_cancelled_parcel_is_replaced_by_a_new_one(
        self, boxnow_configured_tenant
    ):
        order = OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        )
        shipment = BoxNowShipmentFactory(
            order=order,
            with_parcel=True,
            locker_external_id="4",
            parcel_state=BoxNowParcelState.CANCELED,
        )
        old_request, old_parcel = (
            shipment.delivery_request_id,
            shipment.parcel_id,
        )
        client = _mock_client_create_ok()

        # Without the reset the creation returns the dead parcel.
        with patch("shipping_boxnow.client.BoxNowClient", client):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        client.return_value.create_delivery_request.assert_not_called()

        BoxNowCancellation.reset_shipment_for_reissue(shipment)
        with patch("shipping_boxnow.client.BoxNowClient", client):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        shipment.refresh_from_db()
        assert shipment.delivery_request_id == "42224"
        assert shipment.parcel_id == "9219709201"
        assert shipment.parcel_state == BoxNowParcelState.NEW
        assert shipment.cancel_requested_at is None
        assert shipment.metadata["previous_parcels"][0] == {
            "delivery_request_id": old_request,
            "parcel_id": old_parcel,
            "cancelled_at": None,
        }

    @pytest.mark.parametrize(
        "state", [BoxNowParcelState.NEW, BoxNowParcelState.DELIVERED]
    )
    def test_only_a_cancelled_parcel_can_be_reset(self, state):
        shipment = BoxNowShipmentFactory(with_parcel=True, parcel_state=state)

        with pytest.raises(BoxNowAPIError):
            BoxNowCancellation.reset_shipment_for_reissue(shipment)

        shipment.refresh_from_db()
        assert shipment.parcel_id
        assert shipment.parcel_state == state
