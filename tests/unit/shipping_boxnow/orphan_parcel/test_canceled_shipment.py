"""A creation dispatched before staff canceled the shipment asks BoxNow for
nothing (#1139)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.exceptions import BoxNowUnresolvedParcelError
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from shipping_boxnow.tasks import create_boxnow_shipment_for_order
from tests.unit.shipping_boxnow.orphan_parcel.support import (
    _CREATE,
    _paid_order,
    _pending_shipment,
)
from tests.unit.shipping_boxnow.test_client_error_mapping import _response

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("boxnow_configured_tenant"),
]

_CREATED = {"id": "42224", "parcels": [{"id": "9219709201"}]}


def _canceled_after_dispatch():
    """A shipment staff canceled while its creation task still waited: the
    order stays active, nothing was ever sent to BoxNow."""
    order = _paid_order()
    shipment = _pending_shipment(order)
    BoxNowCancellation.cancel_shipment(shipment, reason="staff canceled it")
    shipment.refresh_from_db()
    assert shipment.parcel_state == BoxNowParcelState.CANCELED
    assert not shipment.has_parcel
    return order, shipment


class TestACreationDispatchedBeforeTheShipmentWasCanceled:
    def test_it_sends_nothing_to_boxnow_and_leaves_the_row_as_it_was(
        self, http
    ):
        order, shipment = _canceled_after_dispatch()
        before = {
            "metadata": dict(shipment.metadata),
            "parcel_state": shipment.parcel_state,
            "updated_at": shipment.updated_at,
        }

        result = BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.calls == []
        assert result.pk == shipment.pk
        shipment.refresh_from_db()
        assert "mint_started_at" not in shipment.metadata
        assert {
            "metadata": shipment.metadata,
            "parcel_state": shipment.parcel_state,
            "updated_at": shipment.updated_at,
        } == before
        assert shipment.parcel_id is None
        assert shipment.delivery_request_id is None
        order.refresh_from_db()
        assert order.tracking_number == ""

    def test_the_task_records_a_no_op_without_a_retry_or_an_alert(self, http):
        order, shipment = _canceled_after_dispatch()

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            # ``run``: the body, so a retry would raise (``Retry``) here.
            result = create_boxnow_shipment_for_order.run(order.id)

        assert result == {
            "status": "shipment_canceled",
            "order_id": order.id,
            "parcel_id": None,
        }
        assert http.calls == []
        alert.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert "mint_started_at" not in shipment.metadata

    def test_a_missing_credential_does_not_alert_for_it(self, http):
        order, _shipment = _canceled_after_dispatch()

        with (
            patch(
                "shipping_boxnow.services.common.missing_credentials",
                return_value=["BOXNOW_CLIENT_ID"],
            ),
            patch(
                "shipping.alerts.alert_admins_shipment_creation_failed"
            ) as alert,
        ):
            result = create_boxnow_shipment_for_order.run(order.id)

        assert result["status"] == "shipment_canceled"
        alert.assert_not_called()

    def test_a_reissued_shipment_is_created(self, http):
        order, shipment = _canceled_after_dispatch()
        BoxNowCancellation.reset_shipment_for_reissue(shipment)
        http.answer(_CREATE, _response(200, _CREATED))

        result = create_boxnow_shipment_for_order.run(order.id)

        assert result == {
            "status": "ok",
            "order_id": order.id,
            "parcel_id": "9219709201",
            "delivery_request_id": "42224",
        }
        assert http.routes() == [_CREATE]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.NEW
        assert shipment.parcel_id == "9219709201"
        order.refresh_from_db()
        assert order.tracking_number == "9219709201"


class TestACanceledShipmentWhoseParcelBoxNowMayStillHold:
    """The guard reads after the unresolved-parcel refusal, so a stale
    dispatch still tells staff about a parcel BoxNow may hold."""

    @staticmethod
    def _canceled_with_an_unsettled_parcel():
        order, shipment = _canceled_after_dispatch()
        shipment.metadata = {
            **shipment.metadata,
            "minted_after_cancel": [
                {
                    "delivery_request_id": "42224",
                    "parcel_id": "9219709201",
                    "minted_at": "2026-12-18T10:00:00+00:00",
                    "cancel_error": "BoxNow did not answer",
                }
            ],
        }
        shipment.save(update_fields=["metadata"])
        return order, shipment

    def test_the_creation_still_refuses_with_the_unresolved_parcel_error(
        self, http
    ):
        order, _shipment = self._canceled_with_an_unsettled_parcel()

        with pytest.raises(BoxNowUnresolvedParcelError):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.calls == []

    def test_the_task_alerts_staff_to_release_the_lock(self, http):
        order, shipment = self._canceled_with_an_unsettled_parcel()

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            result = create_boxnow_shipment_for_order.run(order.id)

        assert result["status"] == "unresolved_parcel"
        alert.assert_called_once()
        assert http.calls == []
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
