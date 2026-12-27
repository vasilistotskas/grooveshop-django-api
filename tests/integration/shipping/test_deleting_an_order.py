"""Deleting an order and its courier voucher (#1484).

An order is not deleted while a courier has a voucher of it or may issue one,
so no voucher is left behind and none comes back for it. Once it is deleted,
nothing more is asked of a courier.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import pytest
from django.contrib.messages import get_messages
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone
from django_tenants.utils import schema_context
from rest_framework.test import APIClient

from order.edit_rules import PARCEL_KEEPS_THE_ORDER, VOUCHER_KEEPS_THE_ORDER
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import OrderNotDeletableError
from order.managers.order import ships_nothing_q
from order.models.order import Order
from shipping.enum import VoucherState
from shipping.locks import lock_with_order
from shipping_acs.attention import STRANDED_MINT_AFTER, stale_shipment_q
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsPickupListFactory
from shipping_acs.models import AcsShipment
from shipping_acs.tasks.vouchers import (
    create_acs_voucher_for_order,
    issue_held_acs_vouchers,
)
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.models import BoxNowParcelEvent, BoxNowShipment
from shipping_boxnow.services.tracking import BoxNowTracking
from shipping_boxnow.tasks import create_boxnow_shipment_for_order
from tests.utils.concurrency import in_thread
from tests.utils.orders import staff_client, tracking_of
from tests.utils.staff import stamp_platform_identity
from tests.utils.voucher_states import order_with_voucher
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

NUMBER = "9810000001"
WAIT = 20

ISSUED = VOUCHER_KEEPS_THE_ORDER[VoucherState.ISSUED]
REQUESTED = VOUCHER_KEEPS_THE_ORDER[VoucherState.REQUESTED]
UNKNOWN = VOUCHER_KEEPS_THE_ORDER[VoucherState.UNKNOWN]

#: Every state of a voucher (``tests.utils.voucher_states``) and why its order
#: is not deleted; ``None``: it is.
CASES = [
    (None, None, None),
    ("acs", None, None),
    ("acs", "live", ISSUED),
    ("acs", "claim", REQUESTED),
    # A worker that stopped after it asked, and an answer that was lost.
    ("acs", "expired_claim", UNKNOWN),
    ("acs", "unknown", UNKNOWN),
    ("acs", "canceled_claim", REQUESTED),
    ("acs", "canceled_unknown", UNKNOWN),
    ("acs", "canceled", None),
    ("acs", "held", None),
    ("boxnow", None, None),
    ("boxnow", "live", ISSUED),
    ("boxnow", "claim", REQUESTED),
    ("boxnow", "expired_claim", UNKNOWN),
    ("boxnow", "uncertain", REQUESTED),
    ("boxnow", "handed_to_staff", UNKNOWN),
    ("boxnow", "canceled_handed_to_staff", UNKNOWN),
    ("boxnow", "canceled_cancel_pending", UNKNOWN),
    ("boxnow", "canceled_with_orphan", UNKNOWN),
    ("boxnow", "canceled_resolved", None),
    ("boxnow", "canceled", None),
    ("boxnow", "cleared", None),
]


def _delete(order: Order):
    client = APIClient(headers={"Accept-Language": "en"})
    client.force_authenticate(
        user=stamp_platform_identity(
            UserAccountFactory(is_staff=True, is_superuser=True)
        )
    )
    return client.delete(reverse("order-detail", args=[order.pk]))


def _is_deleted(order: Order) -> bool:
    return Order.objects.all_with_deleted().get(pk=order.pk).is_deleted


@pytest.mark.parametrize(("carrier", "voucher", "why"), CASES)
def test_an_order_is_deleted_when_no_courier_has_or_may_issue_a_voucher(
    carrier, voucher, why
):
    order = order_with_voucher(carrier, voucher)

    response = _delete(order)

    assert _is_deleted(order) is (why is None)
    if why is None:
        assert response.status_code == 204
        return
    assert response.status_code == 409
    assert response.json() == {"detail": str(why), "code": "order_has_voucher"}
    with pytest.raises(OrderNotDeletableError):
        Order.objects.filter(pk=order.pk).delete()


def test_an_order_whose_parcel_left_stays(subtests):
    acs = order_with_voucher("acs", "live")
    AcsShipment.objects.filter(order=acs).update(
        pickup_list=AcsPickupListFactory()
    )
    boxnow = order_with_voucher("boxnow", "live")
    BoxNowShipment.objects.filter(order=boxnow).update(
        parcel_state=BoxNowParcelState.DELIVERED
    )

    for order in (acs, boxnow):
        with subtests.test(order.shipping_provider.code):
            response = _delete(order)

            assert response.status_code == 409
            assert response.json()["detail"] == str(PARCEL_KEEPS_THE_ORDER)
            assert not _is_deleted(order)


class Courier:
    """A carrier whose API answers a request with :data:`NUMBER`."""

    def __init__(self, code: str, monkeypatch) -> None:
        self.code = code
        client = MagicMock()
        api = client.return_value
        if code == "acs":
            monkeypatch.setattr("shipping_acs.client.AcsClient", client)
            api.billing_code = "B"
            self.create = api.create_voucher
            self.create.return_value = {"Voucher_No": NUMBER}
            self.model = AcsShipment
            self.task = create_acs_voucher_for_order
            self.button = "admin:shipping_acs_acsshipment_issue_voucher_now"
        else:
            monkeypatch.setattr("shipping_boxnow.client.BoxNowClient", client)
            self.create = api.create_delivery_request
            self.create.return_value = {"id": "7", "parcels": [{"id": NUMBER}]}
            client.rate_limited_for.return_value = None
            self.model = BoxNowShipment
            self.task = create_boxnow_shipment_for_order
            self.button = (
                "admin:shipping_boxnow_boxnowshipment_create_parcel_action"
            )


@pytest.fixture(params=["acs", "boxnow"])
def courier(request, monkeypatch, acs_and_boxnow_configured_tenant) -> Courier:
    return Courier(request.param, monkeypatch)


class TestWhileTheCourierAnswers:
    def test_the_order_stays_and_takes_its_voucher(self, courier):
        order = order_with_voucher(courier.code, None)
        answer = courier.create.return_value
        refused = []

        def answers_late(*args, **kwargs):
            refused.append(_delete(order).json()["detail"])
            return answer

        courier.create.side_effect = answers_late

        assert courier.task.run(order.pk)["status"] == "ok"

        assert refused == [str(REQUESTED)]
        assert tracking_of(order) == (
            OrderStatus.PROCESSING,
            NUMBER,
            courier.code,
        )

    @pytest.mark.django_db(transaction=True)
    def test_a_deletion_waits_for_a_request_that_is_being_claimed(
        self, courier
    ):
        order = order_with_voucher(courier.code, None)
        schema = connection.schema_name
        failures: list[BaseException] = []

        def delete() -> None:
            with schema_context(schema):
                Order.objects.get(pk=order.pk).delete()

        with transaction.atomic():
            shipment = lock_with_order(
                courier.model.objects.filter(order=order)
            )
            deletion = in_thread(delete, failures)
            assert deletion.blocked_within(WAIT), failures
            shipment.metadata = {"mint_started_at": timezone.now().isoformat()}
            shipment.save(update_fields=["metadata"])
        deletion.finish(WAIT)

        [refused] = failures
        assert isinstance(refused, OrderNotDeletableError)
        assert refused.reason == REQUESTED
        assert not _is_deleted(order)

    @pytest.mark.django_db(transaction=True)
    def test_a_request_waits_for_a_deletion_and_is_not_sent(self, courier):
        order = order_with_voucher(courier.code, None)
        schema = connection.schema_name
        failures: list[BaseException] = []
        results: list[dict] = []

        def request() -> None:
            with schema_context(schema):
                results.append(courier.task.run(order.pk))

        with transaction.atomic():
            Order.objects.get(pk=order.pk).delete()
            asking = in_thread(request, failures)
            assert asking.blocked_within(WAIT), failures
        asking.finish(WAIT)

        assert failures == []
        assert results == [{"status": "not_needed", "order_id": order.pk}]
        courier.create.assert_not_called()


class TestOnceItIsDeleted:
    def test_a_request_queued_before_ends_and_nothing_is_sent(self, courier):
        order = order_with_voucher(courier.code, None)
        order.delete()

        assert courier.task.run(order.pk) == {
            "status": "not_needed",
            "order_id": order.pk,
        }
        courier.create.assert_not_called()

    @pytest.mark.parametrize("voucher", [None, "canceled"])
    def test_its_shipment_asks_for_no_voucher(
        self, courier, voucher, monkeypatch
    ):
        order = order_with_voucher(courier.code, voucher)
        order.delete()
        before = courier.model.objects.filter(order=order).values().get()
        queued = MagicMock()
        monkeypatch.setattr(courier.task, "apply_async", queued)

        response = staff_client().post(
            reverse(courier.button, args=[before["id"]]),
            {"_form_submitted": "on"},
        )

        [said] = [str(each) for each in get_messages(response.wsgi_request)]
        assert said.startswith(f"Order #{order.pk} is deleted or canceled, ")
        queued.assert_not_called()
        after = courier.model.objects.filter(order=order).values().get()
        assert after == before

    def test_a_request_that_acs_held_is_not_sent_later(
        self, monkeypatch, acs_and_boxnow_configured_tenant
    ):
        order = order_with_voucher("acs", "held")
        order.delete()
        queued = MagicMock()
        monkeypatch.setattr(create_acs_voucher_for_order, "apply_async", queued)

        assert issue_held_acs_vouchers.run()["dispatched"] == 0

        queued.assert_not_called()

    def test_staff_are_not_told_that_its_voucher_is_missing(self):
        order = order_with_voucher("acs", None)
        shipments = AcsShipment.objects.filter(order=order)
        shipments.update(created_at=timezone.now() - 2 * STRANDED_MINT_AFTER)
        assert shipments.filter(stale_shipment_q()).exists()

        order.delete()

        assert shipments.get().shipment_state == (
            AcsShipmentState.PENDING_CREATION
        )
        assert not shipments.filter(stale_shipment_q()).exists()

    @pytest.mark.parametrize(
        "event", ["canceled", "final-destination", "delivered"]
    )
    def test_a_late_report_on_its_canceled_parcel_is_kept_and_told_to_nobody(
        self, event, monkeypatch, django_capture_on_commit_callbacks
    ):
        order = order_with_voucher("boxnow", "canceled")
        order.delete()
        shipment = BoxNowShipment.objects.get(order=order)
        told = MagicMock()
        monkeypatch.setattr(
            "shipping_boxnow.tasks.boxnow_send_arrival_notification.apply_async",
            told,
        )
        monkeypatch.setattr(
            BoxNowTracking, "_dispatch_delivered_notification", told
        )

        with django_capture_on_commit_callbacks(execute=True):
            BoxNowTracking.apply_webhook_event(
                {
                    "id": str(uuid.uuid4()),
                    "data": {
                        "parcelId": shipment.parcel_id,
                        "parcelState": event,
                        "event": event,
                        "time": timezone.now().isoformat(),
                    },
                }
            )

        kept = BoxNowParcelEvent.objects.get(shipment=shipment)
        assert kept.parcel_state == event
        stored = Order.objects.deleted_only().get(pk=order.pk)
        assert stored.status == OrderStatus.PROCESSING
        told.assert_not_called()

    @pytest.mark.parametrize("deleted", [False, True])
    def test_the_rule_and_its_query_agree(self, deleted):
        order = order_with_voucher(
            "acs", None, payment_status=PaymentStatus.PENDING
        )
        if deleted:
            order.delete()
        stored = Order.objects.all_with_deleted()

        assert stored.get(pk=order.pk).ships_nothing is deleted
        assert stored.filter(ships_nothing_q(), pk=order.pk).exists() is deleted
