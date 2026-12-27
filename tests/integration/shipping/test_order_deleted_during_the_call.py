"""An order deleted while its courier answers the voucher request (#1484).

The courier issued a voucher, whatever became of the order: its number is
written on the shipment, the courier is asked to cancel it, and staff get the
number when it does not. A request that was not sent yet is not sent.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.urls import reverse

from order.enum.status import OrderStatus, PaymentStatus
from order.managers.order import ships_nothing_q
from order.models.history import OrderHistory
from order.models.order import Order
from shipping.exceptions import ShipmentNotNeededError
from shipping_acs.attention import voucher_requests_unknown
from shipping_acs.exceptions import AcsAPIError, AcsVoucherResolutionError
from shipping_acs.models import AcsShipment, AcsUnrecognisedVoucher
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.tasks.vouchers import (
    create_acs_voucher_for_order,
    issue_held_acs_vouchers,
)
from shipping_boxnow.exceptions import BoxNowAPIError
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from shipping_boxnow.services.parcels import BoxNowParcels
from shipping_boxnow.services.uncertain import BoxNowUncertainCreation
from shipping_boxnow.tasks import (
    create_boxnow_shipment_for_order,
    settle_uncertain_boxnow_creations,
)
from tests.utils.orders import staff_client, tracking_of
from tests.utils.voucher_states import order_with_voucher
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

NUMBER = "9810000001"


def _delete(order: Order) -> None:
    """As ``DELETE /order/{id}`` does."""
    Order.objects.get(pk=order.pk).delete()


class Courier:
    """A carrier's API, whose voucher or parcel is :data:`NUMBER`."""

    def __init__(self, code: str, monkeypatch) -> None:
        self.code = code
        client = MagicMock()
        api = client.return_value
        if code == "acs":
            monkeypatch.setattr("shipping_acs.client.AcsClient", client)
            api.billing_code = "B"
            self.create = api.create_voucher
            self.create.return_value = {"Voucher_No": NUMBER}
            self.cancel = api.delete_voucher
            self.refusal = AcsAPIError(
                alias="ACS_Delete_Voucher", error_message="already printed"
            )
            self.model, self.state = AcsShipment, "shipment_state"
            self.task = create_acs_voucher_for_order
            self.request = AcsVoucherMinting.create_voucher_for_order
            self.button = "admin:shipping_acs_acsshipment_issue_voucher_now"
        else:
            monkeypatch.setattr("shipping_boxnow.client.BoxNowClient", client)
            self.create = api.create_delivery_request
            self.create.return_value = {"id": "7", "parcels": [{"id": NUMBER}]}
            self.cancel = api.cancel_parcel
            client.rate_limited_for.return_value = None
            self.refusal = BoxNowAPIError(400, message="already printed")
            self.model, self.state = BoxNowShipment, "parcel_state"
            self.task = create_boxnow_shipment_for_order
            self.request = BoxNowShipmentCreation.create_shipment_for_order
            self.button = (
                "admin:shipping_boxnow_boxnowshipment_create_parcel_action"
            )

    def order(self, state: str | None = None) -> Order:
        return order_with_voucher(self.code, state)

    def row(self, order: Order) -> dict:
        return self.model.objects.filter(order=order).values().get()

    def number_is_written(self, order: Order) -> bool:
        return NUMBER in str(self.row(order)["metadata"])

    def deletes_the_order_while_answering(self, order: Order) -> None:
        answer = self.create.return_value

        def create(*args, **kwargs):
            _delete(order)
            return answer

        self.create.side_effect = create


@pytest.fixture(params=["acs", "boxnow"])
def courier(request, monkeypatch, acs_and_boxnow_configured_tenant) -> Courier:
    return Courier(request.param, monkeypatch)


@pytest.fixture
def courier_of(monkeypatch, acs_and_boxnow_configured_tenant):
    return lambda code: Courier(code, monkeypatch)


@pytest.fixture
def staff_email(monkeypatch) -> MagicMock:
    sent = MagicMock()
    monkeypatch.setattr("shipping.alerts.send_email", sent)
    return sent


class TestAVoucherThatComesBack:
    def test_is_written_down_and_then_canceled(self, courier, staff_email):
        order = courier.order()
        courier.deletes_the_order_while_answering(order)
        written_first = []
        courier.cancel.side_effect = lambda number: written_first.append(
            courier.number_is_written(order)
        )

        result = courier.task.run(order.pk)

        assert (
            result["status"]
            == {
                "acs": "not_needed",
                "boxnow": "shipment_canceled",
            }[courier.code]
        )
        courier.cancel.assert_called_once_with(NUMBER)
        assert written_first == [True]
        row = courier.row(order)
        assert row[courier.state] == "canceled"
        assert row["metadata"].get("mint_started_at") is None
        staff_email.assert_not_called()

    def test_nothing_is_written_on_the_order_or_sent_to_its_customer(
        self, courier
    ):
        order = courier.order()
        courier.deletes_the_order_while_answering(order)
        mail.outbox.clear()

        courier.task.run(order.pk)

        assert Order.objects.deleted_only().values_list(
            "status", "tracking_number", "shipping_carrier"
        ).get(pk=order.pk) == (OrderStatus.PROCESSING, "", "")
        assert mail.outbox == []

    def test_staff_get_its_number_when_the_courier_does_not_cancel_it(
        self, courier, staff_email
    ):
        order = courier.order()
        courier.deletes_the_order_while_answering(order)
        courier.cancel.side_effect = courier.refusal

        courier.task.run(order.pk)

        [(kind, alert)] = [call.args for call in staff_email.call_args_list]
        assert (kind, alert.order_id, alert.carrier, alert.number) == (
            "ops.voucher_not_canceled",
            order.pk,
            {"acs": "ACS", "boxnow": "BoxNow"}[courier.code],
            NUMBER,
        )
        assert "already printed" in alert.error
        assert courier.number_is_written(order)

    def test_acs_lists_the_one_it_keeps(self, courier_of, staff_email):
        acs = courier_of("acs")
        order = acs.order()
        acs.deletes_the_order_while_answering(order)
        acs.cancel.side_effect = acs.refusal

        acs.task.run(order.pk)

        [kept] = AcsUnrecognisedVoucher.objects.all()
        assert (kept.voucher_no, kept.duplicate_of.order_id) == (
            NUMBER,
            order.pk,
        )

    def test_the_voucher_of_an_order_that_stays_is_saved(self, courier):
        order = courier.order()

        assert courier.task.run(order.pk)["status"] == "ok"

        courier.cancel.assert_not_called()
        assert tracking_of(order) == (
            OrderStatus.PROCESSING,
            NUMBER,
            courier.code,
        )


class TestARequestNotSentYet:
    def test_is_not_sent(self, courier):
        """Deleted after the task read the order, before it had the lock."""
        order = courier.order()
        _delete(order)

        with pytest.raises(ShipmentNotNeededError):
            courier.request(order)

        courier.create.assert_not_called()

    def test_is_refused_at_the_button(self, courier, monkeypatch):
        order = courier.order()
        _delete(order)
        queued = MagicMock()
        monkeypatch.setattr(courier.task, "apply_async", queued)

        response = staff_client().post(
            reverse(courier.button, args=[courier.row(order)["id"]]),
            {"_form_submitted": "on"},
        )

        [said] = [str(each) for each in get_messages(response.wsgi_request)]
        assert said.startswith(f"Order #{order.pk} is canceled or deleted, ")
        queued.assert_not_called()

    def test_one_that_acs_held_is_not_sent_later(self, courier_of, monkeypatch):
        acs = courier_of("acs")
        order = acs.order("held")
        _delete(order)
        queued = MagicMock()
        monkeypatch.setattr(create_acs_voucher_for_order, "apply_async", queued)

        assert issue_held_acs_vouchers.run()["dispatched"] == 0

        queued.assert_not_called()

    @pytest.mark.parametrize("deleted", [False, True])
    def test_the_rule_and_its_query_agree(self, deleted):
        order = order_with_voucher(
            "acs", None, payment_status=PaymentStatus.PENDING
        )
        if deleted:
            _delete(order)
        stored = Order.objects.all_with_deleted()

        assert stored.get(pk=order.pk).ships_nothing is deleted
        assert stored.filter(ships_nothing_q(), pk=order.pk).exists() is deleted


class TestARequestWhoseAnswerWasLost:
    def test_acs_is_closed_by_staff_and_not_requested_again(self, courier_of):
        acs = courier_of("acs")
        order = acs.order("unknown")
        shipment = order.acs_shipment
        _delete(order)
        staff = UserAccountFactory(admin=True)

        with pytest.raises(AcsVoucherResolutionError, match="no longer needs"):
            AcsMintClaims.request_voucher_again(
                shipment, user=staff, note="none there", parcel_here=False
            )
        AcsMintClaims.close_voucher_request(
            shipment, user=staff, note="none there"
        )

        assert not voucher_requests_unknown().exists()

    @pytest.fixture
    def lost(self, courier_of, monkeypatch, settings):
        """BOX NOW lists a parcel for a deleted order whose creation got no
        answer, and none for the order after it."""
        settings.BOXNOW_CREATION_SETTLE_SECONDS = 0
        boxnow = courier_of("boxnow")
        deleted, next_one = boxnow.order("uncertain"), boxnow.order("uncertain")
        _delete(deleted)
        cancel = MagicMock()
        monkeypatch.setattr(
            "shipping_boxnow.services.cancellation.BoxNowCancellation."
            "cancel_shipment",
            cancel,
        )
        monkeypatch.setattr(
            BoxNowParcels, "_live_parcels_at_boxnow", lambda order_id: []
        )
        return deleted, next_one, cancel

    def test_boxnow_is_asked_to_cancel_what_it_holds(self, lost, staff_email):
        deleted, _next_one, cancel = lost

        settled = settle_uncertain_boxnow_creations.run()

        assert settled == {"canceled": 1, "not_created": 1}
        [call] = cancel.call_args_list
        assert call.args[0].order_id == deleted.pk
        assert call.kwargs["reason"] == (
            "The order was deleted before its parcel was created."
        )

    def test_staff_are_told_when_boxnow_does_not(self, staff_email):
        order = order_with_voucher("boxnow", "uncertain")
        _delete(order)

        BoxNowUncertainCreation.report_cancel_refused(order.pk, "too late")

        [(kind, alert)] = [call.args for call in staff_email.call_args_list]
        assert (kind, alert.order_id, alert.number, alert.error) == (
            "ops.voucher_not_canceled",
            order.pk,
            "",
            "too late",
        )
        assert not OrderHistory.objects.filter(
            order_id=order.pk, new_value__note__contains="too late"
        ).exists()
