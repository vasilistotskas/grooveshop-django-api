"""What may change on a placed order (``order.edit_rules``), through each
path that writes one: the API (``OrderWriteSerializer``, a customer or
staff) and the admin's change form (``Order.clean()``).

An order that has a courier voucher nobody canceled has its whole delivery
address locked, at every status and for every carrier. The country and the
region are locked at every moment (the shipping cost and the VAT were
priced for them), and the invoice or receipt stays what checkout accepts.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from django.utils import translation
from rest_framework.test import APIClient

from core.enum import FloorChoicesEnum, LocationChoicesEnum
from country.factories import CountryFactory
from order.edit_rules import (
    ORDER_FIELD_LOCKED,
    PICKUP_POINT_ADDRESS_LOCKED,
    PRICED_ADDRESS_LOCKED,
    RECEIPT_CARRIES_NO_IDENTITY,
    VOUCHER_ADDRESS_LOCKED,
)
from order.enum.status import OrderStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from order.serializers.order_write import OrderWriteSerializer
from pay_way.factories import PayWayFactory
from region.models import Region
from shipping.enum import ShippingKind
from shipping.models import ShippingProvider
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.factories import BoxNowShipmentFactory
from tests.utils.orders import admin_change_form
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

#: A valid Greek landline: the factory's random number is not always one,
#: and the form would then refuse the phone instead of the address.
PHONE = "+302101234567"

#: Every field of the delivery address a voucher locks, as the admin form
#: names it and a value that differs from what the factory writes.
ADDRESS_CHANGES = {
    "street": "Ερμού",
    "street_number": "12",
    "address_line_2": "3ος όροφος",
    "city": "Πάτρα",
    "zipcode": "26221",
    "floor": FloorChoicesEnum.THIRD_FLOOR.value,
    "location_type": LocationChoicesEnum.OFFICE.value,
}
#: The same, as the API names them.
API_ADDRESS_CHANGES = {
    "street": "Ερμού",
    "streetNumber": "12",
    "addressLine2": "3ος όροφος",
    "city": "Πάτρα",
    "zipcode": "26221",
    "floor": FloorChoicesEnum.THIRD_FLOOR.value,
    "locationType": LocationChoicesEnum.OFFICE.value,
}
#: What the factory gives an order, so a test can tell a refusal from a
#: write that went through.
STORED_ADDRESS = {
    "street": "Εγνατίας",
    "street_number": "7",
    "address_line_2": "",
    "city": "Θεσσαλονίκη",
    "zipcode": "54622",
    "floor": FloorChoicesEnum.GROUND_FLOOR.value,
    "location_type": LocationChoicesEnum.HOME.value,
}

CARRIERS = ["acs", "boxnow"]
EVERY_STATUS = list(OrderStatus)


def _order(carrier: str | None, voucher: str | None, **fields) -> Order:
    """A home-delivery order of ``carrier`` whose voucher is ``voucher``:
    ``"live"``, ``"canceled"`` or ``None`` (the shipment row checkout
    writes, before the carrier is asked for one)."""
    order = OrderFactory.create(
        user=fields.pop("user", None) or UserAccountFactory(),
        phone=PHONE,
        pay_way=PayWayFactory(),
        num_order_items=0,
        shipping_kind=fields.pop("shipping_kind", ShippingKind.HOME_DELIVERY),
        shipping_provider=(
            ShippingProvider.objects.get(code=carrier) if carrier else None
        ),
        **STORED_ADDRESS,
        **fields,
    )
    if carrier == "acs":
        AcsShipmentFactory(
            order=order,
            with_voucher=voucher is not None,
            **(
                {"shipment_state": AcsShipmentState.CANCELED}
                if voucher == "canceled"
                else {}
            ),
        )
    elif carrier == "boxnow":
        BoxNowShipmentFactory(
            order=order,
            with_parcel=voucher is not None,
            **(
                {"parcel_state": BoxNowParcelState.CANCELED}
                if voucher == "canceled"
                else {}
            ),
        )
    return order


def _en(message) -> str:
    """``message`` as an English request is answered."""
    with translation.override("en"):
        return str(message)


def _stored(order: Order) -> dict[str, str]:
    order.refresh_from_db()
    return {field: getattr(order, field) for field in STORED_ADDRESS}


def _client(order: Order) -> APIClient:
    client = APIClient(HTTP_ACCEPT_LANGUAGE="en")
    client.force_authenticate(order.user)
    return client


def _patch(order: Order, body: dict[str, object]):
    return _client(order).patch(
        reverse("order-detail", args=[order.pk]), body, format="json"
    )


def _refusals(response) -> dict[str, tuple[str, str]]:
    """Each refused field of a 400 and its message and code."""
    assert response.status_code == 400, response.content
    return {
        field: (found[0]["message"], found[0]["code"])
        for field, found in response.json()["fields"].items()
    }


class TestTheApi:
    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("status", EVERY_STATUS)
    def test_a_voucher_locks_the_whole_address_at_every_status(
        self, carrier, status
    ):
        order = _order(carrier, "live", status=status)

        response = _patch(order, API_ADDRESS_CHANGES)

        assert _refusals(response) == {
            field: (_en(VOUCHER_ADDRESS_LOCKED), ORDER_FIELD_LOCKED)
            for field in API_ADDRESS_CHANGES
        }
        assert _stored(order) == STORED_ADDRESS

    @pytest.mark.parametrize("field", API_ADDRESS_CHANGES)
    def test_each_address_field_is_locked_on_its_own(self, field):
        order = _order("acs", "live")

        response = _patch(order, {field: API_ADDRESS_CHANGES[field]})

        assert _refusals(response) == {
            field: (_en(VOUCHER_ADDRESS_LOCKED), ORDER_FIELD_LOCKED)
        }
        assert _stored(order) == STORED_ADDRESS

    @pytest.mark.parametrize("carrier", [None, *CARRIERS])
    @pytest.mark.parametrize("status", EVERY_STATUS)
    def test_without_a_voucher_the_address_stays_editable(
        self, carrier, status
    ):
        """The shipment row checkout writes is not a voucher, and an order
        with no carrier shipment has none."""
        order = _order(carrier, None, status=status)

        response = _patch(
            order,
            {
                key: value
                for key, value in API_ADDRESS_CHANGES.items()
                if key != "zipcode"
            },
        )

        assert response.status_code == 200, response.content
        order.refresh_from_db()
        assert (
            order.street,
            order.street_number,
            order.address_line_2,
            order.city,
            order.floor,
            order.location_type,
        ) == (
            "Ερμού",
            "12",
            "3ος όροφος",
            "Πάτρα",
            FloorChoicesEnum.THIRD_FLOOR.value,
            LocationChoicesEnum.OFFICE.value,
        )

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_canceling_the_voucher_releases_the_lock(self, carrier):
        order = _order(carrier, "canceled")

        response = _patch(order, {"city": "Πάτρα"})

        assert response.status_code == 200, response.content
        assert _stored(order)["city"] == "Πάτρα"

    def test_a_voucher_leaves_the_rest_of_the_order_editable(self):
        order = _order("acs", "live")

        response = _patch(
            order,
            {
                "customerNotes": "Ring twice",
                "firstName": "Ελένη",
                "phone": "+302109876543",
            },
        )

        assert response.status_code == 200, response.content
        order.refresh_from_db()
        assert (order.customer_notes, order.first_name) == (
            "Ring twice",
            "Ελένη",
        )

    def test_sending_the_stored_address_back_is_not_a_change(self):
        order = _order("acs", "live")
        client = _client(order)

        response = client.put(
            reverse("order-detail", args=[order.pk]),
            {**OrderWriteSerializer(order).data, "customer_notes": "Ring"},
            format="json",
        )

        assert response.status_code == 200, response.content

    def test_the_country_keeps_its_own_reason_under_a_voucher(self):
        order = _order("acs", "live")

        response = _patch(order, {"country": CountryFactory().pk})

        assert _refusals(response) == {
            "country": (_en(PRICED_ADDRESS_LOCKED), ORDER_FIELD_LOCKED)
        }

    def test_a_pickup_orders_point_keeps_its_own_reason_under_a_voucher(self):
        order = _order(
            "boxnow", "live", shipping_kind=ShippingKind.PICKUP_POINT
        )

        response = _patch(order, {"street": "Ερμού"})

        assert _refusals(response) == {
            "street": (
                _en(PICKUP_POINT_ADDRESS_LOCKED),
                ORDER_FIELD_LOCKED,
            )
        }

    def test_the_message_says_to_cancel_the_voucher_first(self):
        order = _order("acs", "live")

        message, _code = _refusals(_patch(order, {"city": "Πάτρα"}))["city"]

        assert message == (
            "The order has a courier voucher, so its delivery address can't "
            "change. Cancel the voucher first (or contact the courier), then "
            "change the address."
        )

    def test_the_message_is_greek_in_a_greek_store(self):
        order = _order("acs", "live")
        client = _client(order)
        client.defaults["HTTP_ACCEPT_LANGUAGE"] = "el"

        response = client.patch(
            reverse("order-detail", args=[order.pk]),
            {"city": "Πάτρα"},
            format="json",
        )

        with translation.override("el"):
            greek = str(VOUCHER_ADDRESS_LOCKED)
        assert greek != _en(VOUCHER_ADDRESS_LOCKED)
        assert _refusals(response) == {"city": (greek, ORDER_FIELD_LOCKED)}


class TestTheAdmin:
    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("status", EVERY_STATUS)
    def test_a_voucher_locks_the_whole_address_at_every_status(
        self, carrier, status
    ):
        order = _order(carrier, "live", status=status)

        form = admin_change_form(order, **ADDRESS_CHANGES)

        assert not form.is_valid()
        assert {
            field: [(e.message, e.code) for e in found]
            for field, found in form.errors.as_data().items()
        } == {
            field: [(VOUCHER_ADDRESS_LOCKED, ORDER_FIELD_LOCKED)]
            for field in ADDRESS_CHANGES
        }
        assert _stored(order) == STORED_ADDRESS

    @pytest.mark.parametrize("field", ADDRESS_CHANGES)
    def test_each_address_field_is_locked_on_its_own(self, field):
        order = _order("acs", "live")

        form = admin_change_form(order, **{field: ADDRESS_CHANGES[field]})

        assert not form.is_valid()
        assert list(form.errors) == [field]
        assert form.errors.as_data()[field][0].code == ORDER_FIELD_LOCKED

    @pytest.mark.parametrize("carrier", [None, *CARRIERS])
    @pytest.mark.parametrize("status", EVERY_STATUS)
    def test_without_a_voucher_the_address_stays_editable(
        self, carrier, status
    ):
        order = _order(carrier, None, status=status)

        form = admin_change_form(
            order,
            **{k: v for k, v in ADDRESS_CHANGES.items() if k != "zipcode"},
        )

        assert form.is_valid(), form.errors
        form.save()
        assert _stored(order)["city"] == "Πάτρα"

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_canceling_the_voucher_releases_the_lock(self, carrier):
        order = _order(carrier, "canceled")

        form = admin_change_form(order, city="Πάτρα")

        assert form.is_valid(), form.errors

    def test_a_save_that_leaves_the_address_alone_passes_under_a_voucher(self):
        order = _order("acs", "live")

        form = admin_change_form(order, customer_notes="Call before delivery")

        assert form.is_valid(), form.errors
        form.save()
        order.refresh_from_db()
        assert order.customer_notes == "Call before delivery"

    @pytest.mark.parametrize("field", ["country", "region"])
    def test_the_priced_fields_never_change(self, field):
        order = _order(None, None)
        other = (
            CountryFactory().pk
            if field == "country"
            else Region.objects.filter(country_id=order.country_id)
            .exclude(pk=order.region_id)
            .values_list("pk", flat=True)
            .first()
        )
        assert other not in (None, getattr(order, f"{field}_id"))

        form = admin_change_form(order, **{field: other})

        assert not form.is_valid()
        assert [(e.message, e.code) for e in form.errors.as_data()[field]] == [
            (PRICED_ADDRESS_LOCKED, ORDER_FIELD_LOCKED)
        ]


class TestTheDocument:
    """The invoice or the receipt, as checkout judges it, in the admin."""

    @pytest.fixture(autouse=True)
    def _invoicing_on(self):
        switch_store_settings(B2B_INVOICING_ENABLED=True)

    def test_an_invoice_must_name_the_buyers_tax_identity(self):
        order = _order(None, None)

        form = admin_change_form(order, document_type="INVOICE")

        assert not form.is_valid()
        assert sorted(form.errors) == [
            "billing_activity",
            "billing_company_name",
            "billing_tax_office",
            "billing_vat_id",
        ]

    def test_an_invoice_with_its_identity_saves(self):
        order = _order(None, None)

        form = admin_change_form(
            order,
            document_type="INVOICE",
            billing_vat_id="094014201",
            billing_company_name="Acme ΑΕ",
            billing_tax_office="Α' Θεσσαλονίκης",
            billing_activity="Εμπόριο",
        )

        assert form.is_valid(), form.errors
        form.save()
        order.refresh_from_db()
        assert (order.document_type, order.billing_vat_id) == (
            "INVOICE",
            "094014201",
        )

    def test_a_receipt_carries_no_tax_identity(self):
        order = _order(None, None)

        form = admin_change_form(
            order, billing_vat_id="094014201", billing_company_name="Acme ΑΕ"
        )

        assert not form.is_valid()
        assert {
            field: [e.message for e in found]
            for field, found in form.errors.as_data().items()
        } == {
            "billing_vat_id": [RECEIPT_CARRIES_NO_IDENTITY],
            "billing_company_name": [RECEIPT_CARRIES_NO_IDENTITY],
        }

    def test_a_save_that_leaves_the_document_alone_is_not_judged(self):
        """An invoice order that predates the rule, with no tax office."""
        order = _order(
            None,
            None,
            document_type="INVOICE",
            billing_vat_id="094014201",
            billing_company_name="Acme ΑΕ",
            billing_tax_office="",
            billing_activity="Εμπόριο",
        )

        form = admin_change_form(order, customer_notes="Call before delivery")

        assert form.is_valid(), form.errors
