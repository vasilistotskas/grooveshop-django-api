"""No courier is asked for a parcel of an order that goes another way (#1423).

An order of ACS or BOX NOW with no voucher yet was shipped by hand with another
courier, and the request that still waited for it asked for a voucher all the
same. The order then named a parcel nobody handed over, while the customer had
been emailed the other number. Staff's own request is another matter: an order
marked as shipped with no number can still have its parcel here.
"""

from __future__ import annotations

import html
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.contrib import admin
from django.contrib.messages import get_messages
from django.core import mail
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext, gettext_lazy
from rest_framework import status as http
from rest_framework.test import APIClient

from agent.outbox import _order_state
from core.utils.i18n import store_language
from order.enum.status import OrderStatus
from order.lifecycle.tracking import add_tracking_info
from order.models.history import OrderHistory
from order.models.order import Order
from order.serializers.order_detail import (
    OrderDetailSerializer,
    OrderTrackingSerializer,
)
from shipping.models import ShippingProvider
from shipping.services import ShippingService
from shipping.voucher_requests import (
    ALREADY_ARRIVED,
    HAS_ANOTHER_NUMBER,
    PARCEL_HERE_KEY,
    SHIPPED_WITHOUT_A_NUMBER,
    may_request,
    remedy_with_a_button,
)
from shipping_acs.attention import stale_shipments
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsConfigError,
    AcsRetryableError,
    AcsUndocumentedHttpError,
    AcsVoucherResolutionError,
)
from shipping_acs.models import AcsShipment
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.tasks.vouchers import (
    create_acs_voucher_for_order,
    issue_held_acs_vouchers,
)
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
    BoxNowAuthError,
    BoxNowConfigError,
    BoxNowRetryableError,
    BoxNowUnresolvedParcelError,
)
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.services.uncertain import BoxNowUncertainCreation
from shipping_boxnow.tasks import create_boxnow_shipment_for_order
from tests.utils.orders import admin_change_form, staff_client, tracking_of
from tests.utils.voucher_states import order_with_voucher
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

NUMBER = "9810000001"
CARRIERS = ["acs", "boxnow"]


class Courier:
    """The carrier's API, its task and its admin button. The orders its task is
    queued for wait in :attr:`queued`: a test runs the task when it means to."""

    def __init__(self, code: str, monkeypatch) -> None:
        self.code = code
        self.queued: list[int] = []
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
        monkeypatch.setattr(
            self.task,
            "apply_async",
            lambda *, args, **options: self.queued.extend(args),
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

    def window(self, order: Order) -> str:
        """What the button opens."""
        url = reverse(self.button, args=[self.shipment(order).pk])
        return staff_client().get(url).content.decode()

    def press(self, order: Order, **answer: str) -> list[str]:
        response = staff_client().post(
            reverse(self.button, args=[self.shipment(order).pk]),
            {"_form_submitted": "on", **answer},
        )
        return [str(said) for said in get_messages(response.wsgi_request)]


@pytest.fixture(params=CARRIERS)
def courier(request, monkeypatch, acs_and_boxnow_configured_tenant) -> Courier:
    return Courier(request.param, monkeypatch)


@pytest.fixture
def courier_of(monkeypatch, acs_and_boxnow_configured_tenant):
    return lambda code: Courier(code, monkeypatch)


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


def _is_stranded(order: Order) -> bool:
    AcsShipment.objects.filter(order=order).update(
        created_at=timezone.now() - timedelta(days=3)
    )
    return stale_shipments().filter(order=order).exists()


def _answer_to_the_customer(order: Order):
    client = APIClient()
    client.force_authenticate(order.user)
    return client.get(reverse("order-detail", args=[order.pk]))


def _seen_by_the_customer(order: Order) -> tuple:
    body = _answer_to_the_customer(order).json()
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
        assert result == {"status": "not_requested", "order_id": order.pk}
        assert tracking_of(order) == (OrderStatus.SHIPPED, "EL1", "ELTA")

    def test_a_retry(self, courier_of):
        acs = courier_of("acs")
        order = acs.order()
        acs.create.side_effect = acs.not_reached
        with pytest.raises(AcsRetryableError):
            acs.task.run(order.pk)
        acs.create.reset_mock(side_effect=True)
        add_tracking_info(order, "EL1", "ELTA")

        acs.task.run(order.pk)

        acs.create.assert_not_called()
        assert tracking_of(order) == (OrderStatus.SHIPPED, "EL1", "ELTA")

    def test_shipped_without_a_number(self, courier):
        order = courier.order(status=OrderStatus.SHIPPED)

        courier.task.run(order.pk)

        courier.create.assert_not_called()
        assert tracking_of(order) == (OrderStatus.SHIPPED, "", "")

    def test_a_number_written_before_the_order_is_shipped(self, courier):
        order = courier.order(tracking_number="EL1", shipping_carrier="ELTA")

        courier.task.run(order.pk)

        courier.create.assert_not_called()
        assert tracking_of(order) == (OrderStatus.PROCESSING, "EL1", "ELTA")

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
        assert tracking_of(order) == (OrderStatus.SHIPPED, "EL1", "ELTA")
        assert issue_held_acs_vouchers.run()["dispatched"] == 0


class TestStaffAreTold:
    def test_the_order_and_its_shipment_say_why(self, courier):
        order = courier.order()
        add_tracking_info(order, "EL1", "ELTA")
        mail.outbox.clear()

        courier.task.run(order.pk)

        name = {"acs": "ACS", "boxnow": "BoxNow"}[courier.code]
        with translation.override(store_language()):
            why = str(HAS_ANOTHER_NUMBER)
        assert _shipment_notes(order) == [
            f"Δεν ζητήθηκε voucher από την {name}. {why}"
        ]
        assert mail.outbox == []

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize(
        ("state", "status", "said"),
        [
            (None, OrderStatus.SHIPPED, SHIPPED_WITHOUT_A_NUMBER),
            (None, OrderStatus.DELIVERED, ALREADY_ARRIVED),
            (None, OrderStatus.PROCESSING, None),
            ("live", OrderStatus.SHIPPED, None),
        ],
    )
    def test_its_shipments_page_says_so(self, carrier, state, status, said):
        order = order_with_voucher(carrier, state, status=status)
        shipment = getattr(order, f"{carrier}_shipment")
        meta = shipment._meta

        page = staff_client().get(
            reverse(
                f"admin:{meta.app_label}_{meta.model_name}_change",
                args=[shipment.pk],
            )
        )

        text = html.unescape(page.content.decode())
        assert [
            each
            for each in (
                SHIPPED_WITHOUT_A_NUMBER,
                HAS_ANOTHER_NUMBER,
                ALREADY_ARRIVED,
            )
            if str(each) in text
        ] == ([said] if said else [])

    @pytest.mark.parametrize("state", [None, "canceled"])
    @pytest.mark.parametrize(
        ("status", "why"),
        [
            (OrderStatus.PROCESSING, HAS_ANOTHER_NUMBER),
            (OrderStatus.SHIPPED, HAS_ANOTHER_NUMBER),
            (OrderStatus.DELIVERED, ALREADY_ARRIVED),
        ],
    )
    def test_the_button_says_so_and_asks_for_nothing(
        self, courier, state, status, why
    ):
        order = courier.order(
            state,
            status=status,
            tracking_number="EL1",
            shipping_carrier="ELTA",
        )
        before = _row(courier.shipment(order))

        assert courier.press(order, parcel_here="on") == [str(why)]

        courier.create.assert_not_called()
        assert _row(courier.shipment(order)) == before

    @pytest.mark.parametrize(
        ("fields", "why"),
        [
            ({"status": OrderStatus.PROCESSING}, None),
            # Staff's own press still works.
            ({"status": OrderStatus.SHIPPED}, None),
            (
                {"status": OrderStatus.SHIPPED, "tracking_number": "EL1"},
                HAS_ANOTHER_NUMBER,
            ),
            ({"status": OrderStatus.DELIVERED}, ALREADY_ARRIVED),
        ],
    )
    def test_a_remedy_names_no_button_that_would_do_nothing(self, fields, why):
        order = order_with_voucher(
            "acs", None, **{"tracking_number": "", **fields}
        )

        assert str(remedy_with_a_button(order.pk, "Press it.")) == (
            str(why) if why else "Press it."
        )
        assert str(
            remedy_with_a_button(order.pk, "Press it.", anyway="Add the keys.")
        ) == (f"Add the keys. {why}" if why else "Press it.")

    @pytest.mark.parametrize(
        ("carrier", "service", "error", "first"),
        [
            (
                "acs",
                "AcsVoucherMinting.create_voucher_for_order",
                AcsConfigError("no keys"),
                gettext_lazy("Add the store's ACS credentials."),
            ),
            (
                "boxnow",
                "BoxNowShipmentCreation.create_shipment_for_order",
                BoxNowConfigError("no keys"),
                gettext_lazy("Add the store's BoxNow credentials."),
            ),
        ],
    )
    def test_an_alert_keeps_what_is_still_theirs_to_do(
        self, courier_of, monkeypatch, carrier, service, error, first
    ):
        """The order named left while its request was out; what helps the
        store's other orders stays said."""
        courier = courier_of(carrier)
        order = courier.order(
            status=OrderStatus.SHIPPED,
            tracking_number="EL1",
            shipping_carrier="ELTA",
        )
        monkeypatch.setattr(
            f"{courier.task.__module__}.{service}",
            MagicMock(side_effect=error),
        )

        courier.task.run(order.pk)

        [note] = _shipment_notes(order)
        with translation.override(store_language()):
            assert note.endswith(f". {first} {HAS_ANOTHER_NUMBER}")

    @pytest.mark.parametrize(
        ("carrier", "service", "error", "result"),
        [
            (
                "acs",
                "AcsVoucherMinting.create_voucher_for_order",
                AcsConfigError("no keys"),
                "acs_not_configured",
            ),
            (
                "acs",
                "AcsVoucherMinting.create_voucher_for_order",
                AcsUndocumentedHttpError(
                    alias="ACS_Create_Voucher",
                    error_message="proxy",
                    http_status=404,
                ),
                "acs_api_error",
            ),
            (
                "acs",
                "AcsVoucherMinting.create_voucher_for_order",
                AcsAPIError(
                    alias="ACS_Create_Voucher", error_message="bad address"
                ),
                "acs_api_error",
            ),
            (
                "boxnow",
                "BoxNowShipmentCreation.create_shipment_for_order",
                BoxNowConfigError("no keys"),
                "boxnow_not_configured",
            ),
            (
                "boxnow",
                "BoxNowShipmentCreation.create_shipment_for_order",
                BoxNowUnresolvedParcelError("a parcel may be there"),
                "unresolved_parcel",
            ),
            (
                "boxnow",
                "BoxNowShipmentCreation.create_shipment_for_order",
                BoxNowAPIError(400, code="P402", message="bad locker"),
                "boxnow_api_error",
            ),
        ],
    )
    def test_an_order_shipped_during_the_call_keeps_its_result_and_alert(
        self, courier_of, monkeypatch, carrier, service, error, result
    ):
        courier = courier_of(carrier)
        order = courier.order()

        def shipped_meanwhile(asked):
            Order.objects.filter(pk=asked.pk).update(status=OrderStatus.SHIPPED)
            raise error

        monkeypatch.setattr(
            f"{courier.task.__module__}.{service}", shipped_meanwhile
        )
        alert = MagicMock()
        monkeypatch.setattr("shipping.alerts.send_email", alert)

        assert courier.task.run(order.pk)["status"] == result

        [(kind, said)] = [call.args for call in alert.call_args_list]
        assert (kind, said.order_id) == ("ops.shipment_rejected", order.pk)

    def test_the_sweeps_credentials_alert_is_not_about_one_order(self):
        order = order_with_voucher("boxnow", None, status=OrderStatus.DELIVERED)

        BoxNowUncertainCreation.alert_credentials_refused(
            order.pk, BoxNowAuthError(401, message="no"), waiting=5
        )

        [note] = _shipment_notes(order)
        with translation.override(store_language()):
            assert str(ALREADY_ARRIVED) not in note
            assert (
                gettext(
                    "Check the store's BoxNow credentials (client id and "
                    "secret). The waiting shipments are settled automatically "
                    "once BoxNow accepts them."
                )
                in note
            )

    @pytest.mark.parametrize(
        ("status", "counted"),
        [(OrderStatus.PROCESSING, True), (OrderStatus.SHIPPED, False)],
    )
    def test_its_shipment_is_not_counted_as_stranded(self, status, counted):
        order = order_with_voucher("acs", None, status=status)
        assert _is_stranded(order) is counted


class TestStaffSayTheParcelIsStillHere:
    """Shipped from the list with no number: nothing takes the order back from
    SHIPPED, so staff's own request goes through, once they say so."""

    QUESTION = "The parcel is still here"

    def test_the_window_asks_and_the_voucher_comes(self, courier):
        order = courier.order(status=OrderStatus.SHIPPED)
        assert self.QUESTION in courier.window(order)

        assert courier.press(order) == []
        assert PARCEL_HERE_KEY not in courier.shipment(order).metadata

        assert courier.queued == []

        courier.press(order, parcel_here="on")
        assert courier.queued == [order.pk]
        assert courier.task.run(order.pk)["status"] == "ok"

        assert tracking_of(order) == (OrderStatus.SHIPPED, NUMBER, courier.code)
        assert PARCEL_HERE_KEY not in courier.shipment(order).metadata

    @pytest.mark.parametrize(
        "fields",
        [
            {},
            {
                "status": OrderStatus.SHIPPED,
                "tracking_number": "EL1",
                "shipping_carrier": "ELTA",
            },
            {"status": OrderStatus.DELIVERED},
        ],
    )
    def test_the_window_asks_nothing_else_of_any_other_order(
        self, courier, fields
    ):
        assert self.QUESTION not in courier.window(courier.order(**fields))

    def test_the_request_outlives_a_courier_that_does_not_answer(self, courier):
        order = courier.order(status=OrderStatus.SHIPPED)
        courier.press(order, parcel_here="on")
        courier.create.side_effect = courier.not_reached
        with pytest.raises(type(courier.not_reached)):
            courier.task.run(order.pk)
        courier.create.side_effect = None

        assert courier.task.run(order.pk)["status"] == "ok"

    def test_a_number_written_meanwhile_ends_it(self, courier):
        order = courier.order(status=OrderStatus.SHIPPED)
        courier.press(order, parcel_here="on")
        add_tracking_info(order, "EL1", "ELTA")

        assert courier.task.run(order.pk)["status"] == "not_requested"

        courier.create.assert_not_called()
        assert tracking_of(order) == (OrderStatus.SHIPPED, "EL1", "ELTA")
        assert PARCEL_HERE_KEY not in courier.shipment(order).metadata

    @pytest.mark.parametrize("by_the_form", [False, True])
    def test_a_number_written_after_the_request_failed_ends_it(
        self, courier, by_the_form
    ):
        """No task runs any more that would take the word back."""
        order = courier.order(status=OrderStatus.SHIPPED)
        courier.press(order, parcel_here="on")
        assert PARCEL_HERE_KEY in courier.shipment(order).metadata

        if by_the_form:
            form = admin_change_form(
                Order.objects.get(pk=order.pk),
                tracking_number="EL1",
                shipping_carrier="ELTA",
            )
            assert form.is_valid(), form.errors
            form.save()
        else:
            add_tracking_info(order, "EL1", "ELTA")

        assert PARCEL_HERE_KEY not in courier.shipment(order).metadata

    @pytest.mark.parametrize(
        ("carrier", "reset"),
        [
            ("acs", "AcsVoucherRepairs.reset_shipment_for_remint"),
            ("boxnow", "BoxNowCancellation.reset_shipment_for_reissue"),
        ],
    )
    def test_a_request_that_is_not_made_keeps_no_word(
        self, courier_of, monkeypatch, carrier, reset
    ):
        """The reset of a canceled voucher can refuse after the judging."""
        courier = courier_of(carrier)
        order = _under_its_canceled_number(courier, OrderStatus.SHIPPED)
        module = type(admin.site.get_model_admin(type(courier.shipment(order))))
        monkeypatch.setattr(
            f"{module.__module__}.{reset}",
            MagicMock(side_effect=RuntimeError("in progress")),
        )

        [said] = courier.press(order, parcel_here="on")

        assert "in progress" in said
        assert courier.queued == []
        assert PARCEL_HERE_KEY not in courier.shipment(order).metadata

    def test_the_order_is_judged_again_under_its_lock(
        self, courier, monkeypatch
    ):
        """The window opened before the order was shipped asks nothing, and its
        answer is no word on the parcel."""
        order = courier.order(status=OrderStatus.SHIPPED)
        monkeypatch.setattr(
            "shipping.admin_forms.asks_if_the_parcel_is_here",
            lambda order: False,
        )

        assert courier.press(order) == [str(SHIPPED_WITHOUT_A_NUMBER)]
        assert PARCEL_HERE_KEY not in courier.shipment(order).metadata

    def test_one_that_never_came_is_counted_as_stranded(self, courier_of):
        acs = courier_of("acs")
        order = acs.order(status=OrderStatus.SHIPPED)
        assert not _is_stranded(order)

        acs.press(order, parcel_here="on")

        assert _is_stranded(order)

    @pytest.mark.parametrize(
        ("fields", "counted"),
        [
            ({}, True),
            ({"tracking_number": "EL1", "shipping_carrier": "ELTA"}, False),
            # Of the voucher canceled before the reset: no parcel's.
            ({"tracking_number": "OLD-1", "shipping_carrier": "acs"}, True),
            # The same number, of a parcel staff sent with another courier.
            ({"tracking_number": "OLD-1", "shipping_carrier": "ELTA"}, False),
            ({"status": OrderStatus.DELIVERED}, False),
        ],
    )
    @pytest.mark.parametrize("stamped", [False, True])
    def test_the_count_and_the_request_agree(
        self, courier_of, fields, counted, stamped
    ):
        acs = courier_of("acs")
        order = acs.order(**fields)
        AcsShipment.objects.filter(order=order).update(
            metadata={
                "previous_vouchers": ["OLD-0", "OLD-1"],
                **({PARCEL_HERE_KEY: "2026-12-27"} if stamped else {}),
            }
        )

        assert _is_stranded(order) is counted
        assert may_request(acs.shipment(order)) is counted

    @pytest.mark.parametrize("courier_named", ["boxnow", "Box Now Lockers"])
    @pytest.mark.parametrize(
        ("boxnow", "counted"),
        [
            ({"parcel_id": "BN-1", "parcel_state": "canceled"}, True),
            ({"parcel_id": "BN-1", "parcel_state": "new"}, False),
            ({"metadata": {"previous_parcels": [{"parcel_id": "BN-1"}]}}, True),
            # Reset, then taken over again: a parcel travels under it.
            (
                {
                    "parcel_id": "BN-1",
                    "parcel_state": "new",
                    "metadata": {"previous_parcels": [{"parcel_id": "BN-1"}]},
                },
                False,
            ),
            (
                {
                    "metadata": {
                        "minted_after_cancel": [
                            {"parcel_id": "BN-0", "canceled_at_boxnow": "now"},
                            {"parcel_id": "BN-1"},
                        ]
                    }
                },
                False,
            ),
            (
                {
                    "metadata": {
                        "minted_after_cancel": [
                            {"parcel_id": "BN-1", "canceled_at_boxnow": "now"}
                        ]
                    }
                },
                True,
            ),
            ({"parcel_id": "BN-2", "parcel_state": "canceled"}, False),
        ],
    )
    def test_they_agree_on_a_number_of_the_courier_it_had_before(
        self, courier_of, boxnow, counted, courier_named
    ):
        """The cancel at BOX NOW let staff give the order to ACS, and left the
        number and its courier on it."""
        ShippingProvider.objects.filter(code="boxnow").update(
            name="BOX NOW Lockers"
        )
        acs = courier_of("acs")
        order = acs.order(
            tracking_number="BN-1", shipping_carrier=courier_named
        )
        BoxNowShipmentFactory(order=order, **boxnow)

        assert may_request(acs.shipment(order)) is counted
        assert _is_stranded(order) is counted

    def test_a_canceled_vouchers_successor_that_never_came_is_too(
        self, courier_of
    ):
        acs = courier_of("acs")
        order = _under_its_canceled_number(acs, OrderStatus.SHIPPED)

        acs.press(order, parcel_here="on")

        assert _is_stranded(order)


class TestAVoucherThatWasCanceled:
    """An order shipped under a voucher that staff then canceled has a parcel
    that travels under no number: it did not leave."""

    def test_gets_a_new_one(self, courier):
        order = _under_its_canceled_number(courier, OrderStatus.SHIPPED)

        courier.press(order, parcel_here="on")
        assert courier.task.run(order.pk)["status"] == "ok"

        assert tracking_of(order) == (OrderStatus.SHIPPED, NUMBER, courier.code)

    def test_gets_none_once_the_order_is_delivered(self, courier):
        order = _under_its_canceled_number(courier, OrderStatus.DELIVERED)

        assert courier.press(order) == [str(ALREADY_ARRIVED)]


class TestARequestTheCourierMayHaveTaken:
    """It is settled as for any order, and never sent again."""

    def test_acs_stays_for_staff_to_settle(self, courier_of):
        acs = courier_of("acs")
        order = acs.order("unknown", status=OrderStatus.SHIPPED)

        assert acs.task.run(order.pk)["status"] == "voucher_request_unknown"

        acs.create.assert_not_called()
        [said] = acs.press(order, parcel_here="on")
        assert "“No voucher at ACS: request again”" in said
        assert _shipment_notes(order) == []

    def test_acs_in_flight_is_waited_for(self, courier_of):
        acs = courier_of("acs")
        order = acs.order("claim", status=OrderStatus.SHIPPED)

        with pytest.raises(AcsRetryableError, match="already in progress"):
            acs.task.run(order.pk)

    def test_acs_is_closed_and_not_requested_again(self, courier_of):
        acs = courier_of("acs")
        order = acs.order(
            "unknown",
            status=OrderStatus.SHIPPED,
            tracking_number="EL1",
            shipping_carrier="ELTA",
        )
        shipment = acs.shipment(order)
        staff = UserAccountFactory(admin=True)

        with pytest.raises(AcsVoucherResolutionError) as refusal:
            AcsMintClaims.request_voucher_again(
                shipment, user=staff, note="none there", parcel_here=True
            )
        assert str(refusal.value) == str(HAS_ANOTHER_NUMBER)
        assert acs.shipment(order).voucher_request_unknown_at is not None
        [said] = acs.press(order)
        assert "no other is requested" in said

        AcsMintClaims.close_voucher_request(
            shipment, user=staff, note="none there"
        )
        assert acs.shipment(order).voucher_request_unknown_at is None

    def test_acs_is_requested_again_while_the_parcel_is_here(self, courier_of):
        acs = courier_of("acs")
        order = acs.order("unknown", status=OrderStatus.SHIPPED)
        url = reverse(
            "admin:shipping_acs_acsshipment_request_voucher_again",
            args=[acs.shipment(order).pk],
        )
        answer = {"_form_submitted": "on", "note": "none there"}

        staff_client().post(url, answer)
        assert acs.shipment(order).voucher_request_unknown_at is not None

        staff_client().post(url, {**answer, "parcel_here": "on"})
        assert acs.shipment(order).voucher_request_unknown_at is None
        assert acs.task.run(order.pk)["status"] == "ok"
        assert tracking_of(order) == (OrderStatus.SHIPPED, NUMBER, "acs")

    @pytest.mark.parametrize("state", ["uncertain", "expired_claim"])
    def test_boxnow_is_left_to_the_sweep(self, courier_of, state):
        boxnow = courier_of("boxnow")
        order = boxnow.order(state, status=OrderStatus.SHIPPED)

        assert boxnow.task.run(order.pk)["status"] == "not_requested"

        boxnow.create.assert_not_called()
        metadata = boxnow.shipment(order).metadata
        assert metadata["creation_uncertain_at"] is not None
        assert metadata.get("mint_started_at") is None
        # BOX NOW was asked, and its parcel can still come.
        assert _shipment_notes(order) == []


class TestTheNumberACustomerFollows:
    def test_a_canceled_vouchers_is_not_shown(self, courier):
        order = _under_its_canceled_number(courier, OrderStatus.SHIPPED)

        assert _seen_by_the_customer(order) == ("", "", False, None)
        assert order.tracking_number not in _answer_to_the_customer(order).text
        assert _order_state(order.pk)["tracking_number"] == ""
        looked_up = Order.objects.for_tracking().get(pk=order.pk)
        tracking = OrderTrackingSerializer(looked_up).data["tracking_details"]
        assert tracking["has_tracking"] is False
        # Staff still find the order by it.
        assert tracking_of(order)[1] == order.tracking_number != ""

    def test_a_live_vouchers_is_with_its_label(self, courier):
        order = courier.order("live")
        shipment = courier.shipment(order)

        [answer] = [
            each
            for name, each in _answer_to_the_customer(order).json().items()
            if name in ("acsShipment", "boxnowShipment") and each
        ]

        number = answer["voucherNo" if courier.code == "acs" else "parcelId"]
        assert number == shipment.standing_number is not None
        assert f"/{number}/label.pdf" in answer["labelUrl"]

    @pytest.mark.parametrize(
        ("state", "has"),
        [("live", http.HTTP_200_OK), ("canceled", http.HTTP_404_NOT_FOUND)],
    )
    def test_a_canceled_vouchers_label_is_not_given(
        self, courier, monkeypatch, state, has
    ):
        order = courier.order(state)
        adapter = ShippingService.adapter_for(courier.code)
        monkeypatch.setattr(
            type(adapter), "fetch_label_bytes", lambda *a, **k: b"%PDF"
        )
        client = APIClient()
        client.force_authenticate(order.user)

        response = client.get(reverse("order-shipment-label", args=[order.pk]))

        assert response.status_code == has

    @pytest.mark.parametrize(
        ("state", "has"),
        [("live", http.HTTP_200_OK), ("canceled", http.HTTP_404_NOT_FOUND)],
    )
    def test_nor_by_the_number_a_customer_had_before(
        self, courier, monkeypatch, state, has
    ):
        order = courier.order(state)
        shipment = courier.shipment(order)
        number, fetch, route = {
            "acs": lambda: (
                shipment.voucher_no,
                "shipping_acs.views.shipment.AcsDocuments.fetch_label_bytes",
                "shipping-acs-label",
            ),
            "boxnow": lambda: (
                shipment.parcel_id,
                "shipping_boxnow.views.shipment.BoxNowLabels.fetch_label_bytes",
                "shipping-boxnow-label",
            ),
        }[courier.code]()
        fetched = MagicMock(return_value=b"%PDF")
        monkeypatch.setattr(fetch, fetched)
        client = APIClient()
        client.force_authenticate(order.user)

        response = client.get(reverse(route, args=[number]))

        assert response.status_code == has
        assert fetched.called is (has == http.HTTP_200_OK)

    @pytest.mark.parametrize("cancel_first", [False, True])
    def test_an_answer_is_of_one_moment(self, courier, cancel_first):
        """The voucher is canceled while the answer is written: the number and
        the shipment beside it are both from before, or both from after."""
        order = _under_its_canceled_number(courier, OrderStatus.SHIPPED)
        shipment = courier.shipment(order)
        state = {"acs": "shipment_state", "boxnow": "parcel_state"}[
            courier.code
        ]
        row = type(shipment).objects.filter(pk=shipment.pk)
        if not cancel_first:
            row.update(**{state: "new"})

        read = Order.objects.for_detail().get(pk=order.pk)
        row.update(**{state: "canceled"})
        answer = OrderDetailSerializer(read).data

        number = "" if cancel_first else order.tracking_number
        own = {"acs": "voucher_no", "boxnow": "parcel_id"}[courier.code]
        assert (
            answer["tracking_number"],
            answer["tracking_details"]["has_tracking"],
            answer["shipment"][own],
            answer["shipment"]["label_url"] is not None,
        ) == (number, bool(number), number or None, bool(number))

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
