"""No courier is asked for a parcel of an order that already left (#1423).

An order of ACS or BOX NOW with no voucher yet was shipped by hand with another
courier, and the request that still waited for it asked for a voucher all the
same. The order then named a parcel nobody handed over, while the customer had
been emailed the other number.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation
from rest_framework.test import APIClient

from agent.outbox import _order_state
from core.utils.i18n import store_language
from order.enum.status import OrderStatus
from order.lifecycle.tracking import add_tracking_info
from order.models.history import OrderHistory
from order.models.order import Order
from order.serializers.order_detail import OrderTrackingSerializer
from shipping.alerts import alert_admins_shipment_creation_failed
from shipping.departure import NO_VOUCHER_AFTER_LEAVING
from shipping_acs.attention import stale_shipments
from shipping_acs.exceptions import (
    AcsRetryableError,
    AcsVoucherResolutionError,
)
from shipping_acs.models import AcsShipment
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.tasks.vouchers import (
    create_acs_voucher_for_order,
    issue_held_acs_vouchers,
)
from shipping_boxnow.exceptions import BoxNowRetryableError
from shipping_boxnow.tasks import create_boxnow_shipment_for_order
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.voucher_states import order_with_voucher
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

NUMBER = "9810000001"
CARRIERS = ["acs", "boxnow"]


class Courier:
    """The carrier's API, its task and its admin button."""

    def __init__(self, code: str, monkeypatch) -> None:
        self.code = code
        self.client = MagicMock()
        api = self.client.return_value
        if code == "acs":
            monkeypatch.setattr("shipping_acs.client.AcsClient", self.client)
            api.billing_code = "B"
            self.create = api.create_voucher
            self.create.return_value = {"Voucher_No": NUMBER}
            self.task = create_acs_voucher_for_order
            self.not_reached = AcsRetryableError(
                alias="ACS_Create_Voucher", error_message="no connection"
            )
            self.button = "admin:shipping_acs_acsshipment_issue_voucher_now"
        else:
            monkeypatch.setattr(
                "shipping_boxnow.client.BoxNowClient", self.client
            )
            self.create = api.create_delivery_request
            self.create.return_value = {
                "id": "77",
                "parcels": [{"id": NUMBER}],
            }
            self.task = create_boxnow_shipment_for_order
            self.not_reached = BoxNowRetryableError(503, message="no answer")
            self.button = (
                "admin:shipping_boxnow_boxnowshipment_create_parcel_action"
            )

    def order(self, state: str | None = None, **fields) -> Order:
        return order_with_voucher(
            self.code,
            state,
            **{"tracking_number": "", "shipping_carrier": "", **fields},
        )

    def shipment(self, order: Order):
        relation = {"acs": "acs_shipment", "boxnow": "boxnow_shipment"}
        return getattr(Order.objects.get(pk=order.pk), relation[self.code])

    def press(self, order: Order) -> list[str]:
        response = _staff().post(
            reverse(self.button, args=[self.shipment(order).pk]),
            {"_form_submitted": "on"},
        )
        return [str(said) for said in get_messages(response.wsgi_request)]


@pytest.fixture(params=CARRIERS)
def courier(request, monkeypatch, acs_and_boxnow_configured_tenant) -> Courier:
    return Courier(request.param, monkeypatch)


@pytest.fixture
def courier_of(monkeypatch, acs_and_boxnow_configured_tenant):
    return lambda code: Courier(code, monkeypatch)


def _staff() -> Client:
    client = Client(headers={"Accept-Language": "en"})
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


def _tracking(order: Order) -> tuple[str, str, str]:
    return Order.objects.values_list(
        "status", "tracking_number", "shipping_carrier"
    ).get(pk=order.pk)


def _under_its_canceled_number(courier: Courier, status: str) -> Order:
    order = courier.order("canceled", status=status)
    shipment = courier.shipment(order)
    order.tracking_number = {
        "acs": lambda: shipment.voucher_no,
        "boxnow": lambda: shipment.parcel_id,
    }[courier.code]()
    order.shipping_carrier = courier.code
    order.save(update_fields=["tracking_number", "shipping_carrier"])
    return order


def _shipment_notes(order: Order) -> list[str]:
    """What the order's history says of its courier shipment."""
    notes = OrderHistory.objects.filter(
        order=order, change_type=OrderHistory.OrderHistoryChangeType.NOTE
    ).values_list("new_value__note", flat=True)
    return [note for note in notes if "ACS" in note or "BoxNow" in note]


def _row(shipment) -> dict:
    return type(shipment).objects.filter(pk=shipment.pk).values().get()


def _seen_by_the_customer(order: Order) -> tuple:
    client = APIClient()
    client.force_authenticate(order.user)
    body = client.get(reverse("order-detail", args=[order.pk])).json()
    details = body["trackingDetails"]
    return (
        body["trackingNumber"],
        details["trackingNumber"],
        details["hasTracking"],
        details["trackingUrl"],
    )


class TestARequestThatStillWaited:
    def test_the_first_request(self, courier):
        order = courier.order()
        add_tracking_info(order, "EL1", "ELTA")

        result = courier.task.run(order.pk)

        courier.create.assert_not_called()
        assert result == {"status": "order_left", "order_id": order.pk}
        assert _tracking(order) == (OrderStatus.SHIPPED, "EL1", "ELTA")

    def test_a_retry(self, courier):
        order = courier.order()
        courier.create.side_effect = courier.not_reached
        with pytest.raises(type(courier.not_reached)):
            courier.task.run(order.pk)
        courier.create.reset_mock(side_effect=True)
        add_tracking_info(order, "EL1", "ELTA")

        courier.task.run(order.pk)

        courier.create.assert_not_called()
        assert _tracking(order) == (OrderStatus.SHIPPED, "EL1", "ELTA")

    def test_shipped_from_the_list_of_orders(self, courier):
        order = courier.order()
        _staff().post(
            reverse("admin:order_order_changelist"),
            {"action": "mark_as_shipped", "_selected_action": [order.pk]},
        )
        assert _tracking(order) == (OrderStatus.SHIPPED, "", "")

        courier.task.run(order.pk)

        courier.create.assert_not_called()
        assert _tracking(order) == (OrderStatus.SHIPPED, "", "")

    @pytest.mark.parametrize(
        "status",
        [
            OrderStatus.SHIPPED,
            OrderStatus.DELIVERED,
            OrderStatus.COMPLETED,
            OrderStatus.RETURNED,
        ],
    )
    def test_whatever_became_of_the_order_since(self, courier, status):
        order = courier.order(
            status=status, tracking_number="EL1", shipping_carrier="ELTA"
        )

        courier.task.run(order.pk)

        courier.create.assert_not_called()

    def test_a_held_request(self, monkeypatch, courier_of):
        acs = courier_of("acs")
        order = acs.order(
            "held",
            status=OrderStatus.SHIPPED,
            tracking_number="EL1",
            shipping_carrier="ELTA",
        )
        monkeypatch.setattr(
            create_acs_voucher_for_order,
            "apply_async",
            lambda *, args, countdown: create_acs_voucher_for_order.run(*args),
        )
        assert issue_held_acs_vouchers.run()["dispatched"] == 1

        acs.create.assert_not_called()
        assert acs.shipment(order).voucher_request_held_at is None
        assert _tracking(order) == (OrderStatus.SHIPPED, "EL1", "ELTA")
        assert issue_held_acs_vouchers.run()["dispatched"] == 0


class TestStaffAreTold:
    def test_the_order_and_its_shipment_say_why(self, courier):
        order = courier.order()
        add_tracking_info(order, "EL1", "ELTA")
        mail.outbox.clear()

        courier.task.run(order.pk)

        name = {"acs": "ACS", "boxnow": "BoxNow"}[courier.code]
        with translation.override(store_language()):
            why = str(NO_VOUCHER_AFTER_LEAVING)
        assert _shipment_notes(order) == [
            f"Δεν ζητήθηκε voucher από την {name}. {why}"
        ]
        assert mail.outbox == []

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize(
        ("state", "status", "said"),
        [
            (None, OrderStatus.SHIPPED, True),
            (None, OrderStatus.PROCESSING, False),
            ("live", OrderStatus.SHIPPED, False),
        ],
    )
    def test_its_shipments_page_says_so(self, carrier, state, status, said):
        order = order_with_voucher(carrier, state, status=status)
        shipment = getattr(order, f"{carrier}_shipment")
        meta = shipment._meta

        page = _staff().get(
            reverse(
                f"admin:{meta.app_label}_{meta.model_name}_change",
                args=[shipment.pk],
            )
        )

        assert (str(NO_VOUCHER_AFTER_LEAVING) in page.content.decode()) is said

    @pytest.mark.parametrize("state", [None, "canceled"])
    def test_the_button_says_so_and_asks_for_nothing(self, courier, state):
        order = courier.order(
            state,
            status=OrderStatus.SHIPPED,
            tracking_number="EL1",
            shipping_carrier="ELTA",
        )
        before = _row(courier.shipment(order))

        assert courier.press(order) == [str(NO_VOUCHER_AFTER_LEAVING)]

        courier.create.assert_not_called()
        assert _row(courier.shipment(order)) == before

    def test_a_failure_names_no_button_that_would_do_nothing(self):
        order = order_with_voucher("acs", None, status=OrderStatus.SHIPPED)

        alert_admins_shipment_creation_failed(
            order_id=order.pk, carrier="ACS", error="bad", remedy="Press it."
        )

        with translation.override(store_language()):
            why = str(NO_VOUCHER_AFTER_LEAVING)
        [note] = _shipment_notes(order)
        assert note.endswith(f": bad. {why}")

    @pytest.mark.parametrize(
        ("status", "counted"),
        [(OrderStatus.PROCESSING, True), (OrderStatus.SHIPPED, False)],
    )
    def test_its_shipment_is_not_counted_as_stranded(self, status, counted):
        order = order_with_voucher("acs", None, status=status)
        shipments = AcsShipment.objects.filter(order=order)
        shipments.update(created_at=timezone.now() - timedelta(days=3))

        assert stale_shipments().filter(order=order).exists() is counted


class TestAVoucherThatWasCanceled:
    """An order shipped under a voucher that staff then canceled has a parcel
    that travels under no number: it did not leave."""

    def test_gets_a_new_one(self, courier):
        order = _under_its_canceled_number(courier, OrderStatus.SHIPPED)

        assert str(NO_VOUCHER_AFTER_LEAVING) not in courier.press(order)
        assert courier.task.run(order.pk)["status"] == "ok"

        assert _tracking(order) == (OrderStatus.SHIPPED, NUMBER, courier.code)

    def test_gets_none_once_the_order_is_delivered(self, courier):
        order = _under_its_canceled_number(courier, OrderStatus.DELIVERED)

        assert courier.press(order) == [str(NO_VOUCHER_AFTER_LEAVING)]


class TestARequestTheCourierMayHaveTaken:
    """It is settled as for any order, and never sent again."""

    def test_acs_stays_for_staff_to_settle(self, courier_of):
        acs = courier_of("acs")
        order = acs.order("unknown", status=OrderStatus.SHIPPED)

        assert acs.task.run(order.pk)["status"] == "voucher_request_unknown"

        acs.create.assert_not_called()
        [said] = acs.press(order)
        assert "the order has already shipped" in said
        assert _shipment_notes(order) == []

    def test_acs_in_flight_is_waited_for(self, courier_of):
        acs = courier_of("acs")
        order = acs.order("claim", status=OrderStatus.SHIPPED)

        with pytest.raises(AcsRetryableError, match="already in progress"):
            acs.task.run(order.pk)

    def test_acs_is_closed_and_not_requested_again(self, courier_of):
        acs = courier_of("acs")
        order = acs.order("unknown", status=OrderStatus.SHIPPED)
        shipment = acs.shipment(order)
        staff = UserAccountFactory(admin=True)

        with pytest.raises(AcsVoucherResolutionError) as refusal:
            AcsMintClaims.request_voucher_again(
                shipment, user=staff, note="none there"
            )
        assert str(refusal.value) == str(NO_VOUCHER_AFTER_LEAVING)
        assert acs.shipment(order).voucher_request_unknown_at is not None

        AcsMintClaims.close_voucher_request(
            shipment, user=staff, note="none there"
        )
        assert acs.shipment(order).voucher_request_unknown_at is None

    @pytest.mark.parametrize("state", ["uncertain", "expired_claim"])
    def test_boxnow_is_left_to_the_sweep(self, courier_of, state):
        boxnow = courier_of("boxnow")
        order = boxnow.order(state, status=OrderStatus.SHIPPED)

        assert boxnow.task.run(order.pk)["status"] == "order_left"

        boxnow.create.assert_not_called()
        metadata = boxnow.shipment(order).metadata
        assert metadata["creation_uncertain_at"] is not None
        assert metadata.get("mint_started_at") is None


class TestTheNumberACustomerFollows:
    def test_a_canceled_vouchers_is_not_shown(self, courier):
        order = _under_its_canceled_number(courier, OrderStatus.SHIPPED)

        assert _seen_by_the_customer(order) == ("", "", False, None)
        assert _order_state(order.pk)["tracking_number"] == ""
        looked_up = Order.objects.for_tracking().get(pk=order.pk)
        tracking = OrderTrackingSerializer(looked_up).data["tracking_details"]
        assert tracking["has_tracking"] is False
        # Staff still find the order by it.
        assert _tracking(order)[1] == order.tracking_number != ""

    def test_the_parcels_own_is(self, courier):
        order = courier.order(
            "canceled",
            status=OrderStatus.SHIPPED,
            tracking_number="EL1",
            shipping_carrier="ELTA",
        )

        assert _seen_by_the_customer(order) == (
            "EL1",
            "EL1",
            True,
            "https://www.elta.gr/en/tracking?code=EL1",
        )
        assert _order_state(order.pk)["tracking_number"] == "EL1"
