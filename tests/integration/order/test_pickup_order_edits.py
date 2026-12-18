"""A pickup-point order after it is placed: staff can still save it, and
its owner cannot write a buyer's address over the point's.

``_deliver_to_pickup_point`` stores the point's address, with an empty
``street_number`` where the point's street line names no number.
"""

from __future__ import annotations

import pytest
from django.core.exceptions import NON_FIELD_ERRORS
from django.urls import reverse
from djmoney.money import Money
from rest_framework.test import APIClient

from order.enum.status import PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from order.serializers.order_write import OrderWriteSerializer
from pay_way.factories import PayWayFactory
from shipping.enum import ShippingKind
from tests.utils.orders import admin_change_form
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

#: A valid Greek landline: the factory's random number is not always one,
#: and the form would then refuse the phone instead of the address.
PHONE = "+302101234567"


def _pickup_order(**fields) -> Order:
    return OrderFactory.create(
        shipping_kind=ShippingKind.PICKUP_POINT,
        street="Πειραιώς 193, Πετράλωνα",
        street_number="",
        address_line_2="",
        floor="",
        location_type="",
        phone=PHONE,
        pay_way=PayWayFactory(),
        num_order_items=0,
        **fields,
    )


class TestTheAdmin:
    def test_saves_a_pickup_order_whose_point_names_no_number(self):
        order = _pickup_order()

        form = admin_change_form(order, customer_notes="Call before delivery")

        assert form.is_valid(), form.errors
        form.save()
        order.refresh_from_db()
        assert order.customer_notes == "Call before delivery"
        assert order.street_number == ""

    def test_still_needs_a_number_on_a_home_delivery(self):
        order = OrderFactory(
            shipping_kind=ShippingKind.HOME_DELIVERY,
            phone=PHONE,
            pay_way=PayWayFactory(),
            num_order_items=0,
        )

        form = admin_change_form(order, street_number="")

        assert not form.is_valid()
        assert list(form.errors) == ["street_number"]

    def test_shows_a_payment_it_cannot_save_as_the_orders_error(self):
        """A COMPLETED payment with nothing due that no deduction covers
        (``Order._payment_consistency_errors``). The admin shows the amount
        due and the payment status read-only, so the refusal is the
        form's own, never a 500."""
        order = OrderFactory.create(
            phone=PHONE,
            pay_way=PayWayFactory(),
            num_order_items=1,
            payment_status=PaymentStatus.COMPLETED,
        )
        Order.objects.filter(pk=order.pk).update(amount_due=Money(0, "EUR"))
        order.refresh_from_db()

        form = admin_change_form(order, customer_notes="Call before delivery")

        assert not form.is_valid()
        assert list(form.errors) == [NON_FIELD_ERRORS]


class TestTheOwner:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("addressLine2", "3ος όροφος"),
            ("street", "Ερμού"),
            ("streetNumber", "12"),
            ("floor", "SECOND_FLOOR"),
        ],
    )
    def test_cannot_write_an_address_over_the_points(self, field, value):
        owner = UserAccountFactory()
        order = _pickup_order(user=owner)
        client = APIClient()
        client.force_authenticate(owner)

        response = client.patch(
            reverse("order-detail", args=[order.pk]),
            {field: value},
            format="json",
        )

        assert response.status_code == 400, response.content
        assert response.json()["fields"][field][0]["code"] == (
            "order_field_locked"
        )
        order.refresh_from_db()
        assert order.address_line_2 == ""
        assert order.street == "Πειραιώς 193, Πετράλωνα"

    def test_can_echo_the_points_empty_number(self):
        """A client sends back what ``GET`` gave it: the point's street
        line named no number, so the number is empty."""
        owner = UserAccountFactory()
        order = _pickup_order(user=owner)
        client = APIClient()
        client.force_authenticate(owner)
        url = reverse("order-detail", args=[order.pk])

        patched = client.patch(
            url,
            {"streetNumber": "", "customerNotes": "Ring twice"},
            format="json",
        )
        body = {
            **OrderWriteSerializer(order).data,
            "customer_notes": "Call before delivery",
        }
        put = client.put(url, body, format="json")

        assert patched.status_code == 200, patched.content
        assert put.status_code == 200, put.content
        order.refresh_from_db()
        assert (order.street_number, order.customer_notes) == (
            "",
            "Call before delivery",
        )

    def test_still_needs_a_number_on_a_home_delivery(self):
        owner = UserAccountFactory()
        order = OrderFactory.create(
            user=owner,
            shipping_kind=ShippingKind.HOME_DELIVERY,
            phone=PHONE,
            pay_way=PayWayFactory(),
            num_order_items=0,
        )
        client = APIClient()
        client.force_authenticate(owner)

        response = client.patch(
            reverse("order-detail", args=[order.pk]),
            {"streetNumber": " "},
            format="json",
        )

        assert response.status_code == 400, response.content
        assert response.json()["fields"]["streetNumber"][0]["code"] == "blank"

    def test_can_still_change_what_is_not_the_address(self):
        owner = UserAccountFactory()
        order = _pickup_order(user=owner)
        client = APIClient()
        client.force_authenticate(owner)

        response = client.patch(
            reverse("order-detail", args=[order.pk]),
            {"customerNotes": "Call before delivery"},
            format="json",
        )

        assert response.status_code == 200, response.content
        order.refresh_from_db()
        assert order.customer_notes == "Call before delivery"
