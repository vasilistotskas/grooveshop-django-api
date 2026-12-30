"""Whoever ships an order is told of the voucher request it ends (#1423).

The voucher still to come is given up once the order is shipped, so each way to
ship one says so first, and judges it again under the order's lock.
"""

from __future__ import annotations

import html
import re

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from rest_framework import status as http
from rest_framework.test import APIClient

from order.enum.status import OrderStatus
from order.models.order import Order
from order.signals import order_shipped
from shipping.voucher_requests import (
    REQUEST_WILL_BE_DROPPED,
)
from shipping_acs.models import AcsShipment
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.cancellation import BoxNowCancellation
from tests.utils.orders import staff_client, tracking_of
from tests.utils.voucher_states import order_with_voucher
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

NUMBER = "9810000001"
CARRIERS = ["acs", "boxnow"]


def _ask_again(order: Order) -> None:
    """Staff make the canceled shipment of *order* wait for a voucher again."""
    if order.shipping_provider.code == "acs":
        AcsVoucherRepairs.reset_shipment_for_remint(
            AcsShipment.objects.get(order=order)
        )
    else:
        BoxNowCancellation.reset_shipment_for_reissue(
            BoxNowShipment.objects.get(order=order)
        )


class TestBeforeItIsShipped:
    """Whoever ships it is told that the voucher still to come is given up."""

    def _ship_from_the_list(self, *orders: Order, **answer):
        return staff_client().post(
            reverse("admin:order_order_changelist"),
            {
                "action": "mark_as_shipped",
                "_selected_action": [order.pk for order in orders],
                **answer,
            },
        )

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_the_list_asks_first(self, carrier):
        order = order_with_voucher(carrier, None, shipping_carrier="")

        page = self._ship_from_the_list(order)

        assert str(REQUEST_WILL_BE_DROPPED) in html.unescape(
            page.content.decode()
        )
        assert tracking_of(order)[0] == OrderStatus.PROCESSING

        self._answer(page)
        assert tracking_of(order) == (OrderStatus.SHIPPED, "", "")

    @staticmethod
    def _answer(page) -> list[str]:
        """Presses the page's button, and what staff are told after it."""
        fields: dict[str, list[str]] = {}
        for name, value in re.findall(
            r'<input type="hidden" name="([^"]+)" value="([^"]*)">',
            page.content.decode(),
        ):
            fields.setdefault(name, []).append(html.unescape(value))
        response = staff_client().post(
            reverse("admin:order_order_changelist"), fields
        )
        return [str(said) for said in get_messages(response.wsgi_request)]

    @staticmethod
    def _left_out(order: Order) -> str:
        return f"Order {order.pk} skipped: {REQUEST_WILL_BE_DROPPED}"

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_a_request_the_answered_page_did_not_name_is_left_out(
        self, carrier
    ):
        named, other = (
            order_with_voucher(carrier, state, tracking_number="")
            for state in (None, "canceled")
        )
        page = self._ship_from_the_list(named, other)
        _ask_again(other)

        said = self._answer(page)

        assert self._left_out(other) in said
        assert self._left_out(named) not in said
        assert [tracking_of(each)[0] for each in (named, other)] == [
            OrderStatus.SHIPPED,
            OrderStatus.PROCESSING,
        ]

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_one_made_while_the_orders_ship_is_left_out(self, carrier):
        """After the list was judged, with nothing to ask: each order is
        judged again as its turn comes."""
        orders = [
            order_with_voucher(carrier, "canceled", tracking_number="")
            for _each in range(2)
        ]
        shipped = []

        def ask_for_the_other(sender, order, **kwargs):
            shipped.append(order.pk)
            if len(shipped) == 1:
                _ask_again(next(o for o in orders if o.pk != order.pk))

        order_shipped.connect(ask_for_the_other)
        try:
            response = self._ship_from_the_list(*orders)
        finally:
            order_shipped.disconnect(ask_for_the_other)

        [left] = [each for each in orders if each.pk not in shipped]
        assert self._left_out(left) in [
            str(said) for said in get_messages(response.wsgi_request)
        ]
        assert tracking_of(left)[0] == OrderStatus.PROCESSING

    def test_a_named_request_that_got_its_voucher_ships(self):
        order = order_with_voucher("acs", None, tracking_number="")
        page = self._ship_from_the_list(order)
        AcsShipment.objects.filter(order=order).update(
            voucher_no=NUMBER, shipment_state="new"
        )

        self._answer(page)

        assert tracking_of(order)[0] == OrderStatus.SHIPPED

    @pytest.mark.parametrize(
        ("carrier", "state"),
        [("acs", "live"), ("boxnow", "live"), ("acs", "claim"), (None, None)],
    )
    def test_the_list_asks_nothing_where_nothing_is_given_up(
        self, carrier, state
    ):
        order = order_with_voucher(carrier, state, tracking_number="")

        self._ship_from_the_list(order)

        assert tracking_of(order)[0] == OrderStatus.SHIPPED

    def test_one_that_does_not_ship_stays(self):
        order, delivered = (
            order_with_voucher("acs", None),
            order_with_voucher("acs", None, status=OrderStatus.DELIVERED),
        )

        page = self._ship_from_the_list(order, delivered)

        assert [each for each, *_ in page.context["changes"]] == [order]
        assert [each for each, _why in page.context["stays"]] == [delivered]

    @pytest.mark.parametrize(
        ("state", "said"), [(None, True), ("live", False), ("claim", False)]
    )
    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_the_ship_window_says_so(self, carrier, state, said):
        order = order_with_voucher(carrier, state, tracking_number="")

        page = staff_client().get(
            reverse("admin:order_order_ship_order", args=[order.pk])
        )

        assert (REQUEST_WILL_BE_DROPPED in page.context["form"].effects()) is (
            said
        )

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_a_window_that_did_not_say_so_ships_nothing(self, carrier):
        order = order_with_voucher(carrier, "canceled", tracking_number="")
        url = reverse("admin:order_order_ship_order", args=[order.pk])
        form = staff_client().get(url).context["form"]
        assert REQUEST_WILL_BE_DROPPED not in form.effects()
        _ask_again(order)

        response = staff_client().post(
            url, {"_form_submitted": "on", "shown": form["shown"].value()}
        )

        [said] = [str(each) for each in get_messages(response.wsgi_request)]
        assert said.startswith("Nothing was changed: ")
        assert tracking_of(order)[0] == OrderStatus.PROCESSING


class TestTheStaffApi:
    """``update_status`` asks as the window does: a refusal with the way out."""

    @staticmethod
    def _ship(order: Order, **answer):
        client = APIClient(headers={"Accept-Language": "en"})
        client.force_authenticate(UserAccountFactory(admin=True))
        return client.post(
            reverse("order-update-status", args=[order.pk]),
            {"status": "SHIPPED", **answer},
            format="json",
        )

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_a_waiting_request_is_named_first(self, carrier):
        order = order_with_voucher(carrier, None)

        refused = self._ship(order)

        assert refused.status_code == http.HTTP_409_CONFLICT
        assert refused.json() == {
            "detail": str(REQUEST_WILL_BE_DROPPED),
            "code": "voucher_request_waiting",
        }
        assert tracking_of(order)[0] == OrderStatus.PROCESSING

        assert (
            self._ship(order, dropVoucherRequest=True).status_code
            == http.HTTP_200_OK
        )
        assert tracking_of(order)[0] == OrderStatus.SHIPPED

    @pytest.mark.parametrize(
        ("carrier", "state"),
        [("acs", "live"), ("boxnow", "claim"), (None, None)],
    )
    def test_nothing_is_asked_where_nothing_is_given_up(self, carrier, state):
        order = order_with_voucher(carrier, state)

        assert self._ship(order).status_code == http.HTTP_200_OK

    def test_a_status_the_order_does_not_take_says_only_that(self):
        order = order_with_voucher("acs", None, status=OrderStatus.PENDING)

        assert self._ship(order).json()["code"] == "invalid_status_transition"
