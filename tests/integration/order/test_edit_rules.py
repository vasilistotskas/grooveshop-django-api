"""What may change on a placed order (``order.edit_rules``), through each
path that writes one: the API (``OrderWriteSerializer``, a customer or
staff) and the admin's change form (``Order.clean()``).

An order that has a courier voucher nobody canceled has its whole delivery
address locked, at every status and for every carrier. The country and the
region are locked at every moment (the shipping cost and the VAT were
priced for them), and the invoice or receipt stays what checkout accepts.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import OperationalError, connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation
from django_tenants.utils import schema_context
from rest_framework.test import APIClient

from core.enum import FloorChoicesEnum, LocationChoicesEnum
from country.factories import CountryFactory
from order.admin.order import OrderAdmin
from order.edit_rules import (
    ORDER_FIELD_LOCKED,
    PICKUP_POINT_ADDRESS_LOCKED,
    PRICED_ADDRESS_LOCKED,
    RECEIPT_CARRIES_NO_IDENTITY,
    VOUCHER_DELIVERY_LOCKED,
)
from order.enum.document_type import OrderDocumentTypeEnum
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
from tests.utils.concurrency import in_thread
from tests.utils.orders import admin_change_form
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

#: Seconds a probing thread has to finish.
WAIT = 10

#: A valid Greek landline: the factory's random number is not always one,
#: and the form would then refuse the phone instead of the address.
PHONE = "+302101234567"

#: A Greek ΑΦΜ whose check digit is right.
VAT_ID = "094014201"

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


#: Stand for the moment the test runs and for an hour before it (a claim a
#: stopped worker left), in the form each column holds.
NOW = "now"
LONG_AGO = "long ago"
MOMENTS = {NOW: timedelta(0), LONG_AGO: timedelta(hours=1)}


def _row(spec: dict) -> dict:
    """``spec`` with each moment made a time: a timestamp column takes a
    datetime, a key of the shipment's metadata its ISO string."""
    now = timezone.now()

    def at(value, *, iso: bool):
        if value not in MOMENTS:
            return value
        moment = now - MOMENTS[value]
        return moment.isoformat() if iso else moment

    return {
        key: (
            {k: at(v, iso=True) for k, v in value.items()}
            if key == "metadata"
            else at(value, iso=False)
        )
        for key, value in spec.items()
    }


#: The shipment row of each state of a voucher, by carrier. ``None`` is the
#: row checkout writes before the carrier is asked for a voucher.
ACS_SHIPMENTS = {
    None: {},
    "live": {"with_voucher": True},
    # A cancel leaves the number on the row.
    "canceled": {
        "with_voucher": True,
        "shipment_state": AcsShipmentState.CANCELED,
    },
    "claim": {"metadata": {"mint_started_at": NOW}},
    # Left by a worker that stopped after the request may have left.
    "expired_claim": {"metadata": {"mint_started_at": LONG_AGO}},
    "unknown": {"voucher_request_unknown_at": NOW},
    # Canceled locally while ACS may still mint (staff cancel the shipment
    # before they resolve the request): no voucher number to be canceled.
    "canceled_claim": {
        "shipment_state": AcsShipmentState.CANCELED,
        "metadata": {"mint_started_at": NOW},
    },
    "canceled_unknown": {
        "shipment_state": AcsShipmentState.CANCELED,
        "voucher_request_unknown_at": NOW,
    },
    # Kept from ACS by the voucher hold: never sent.
    "held": {"voucher_request_held_at": NOW},
}
BOXNOW_SHIPMENTS = {
    None: {},
    "live": {"with_parcel": True},
    "canceled": {
        "with_parcel": True,
        "parcel_state": BoxNowParcelState.CANCELED,
    },
    "claim": {"metadata": {"mint_started_at": NOW}},
    "expired_claim": {"metadata": {"mint_started_at": LONG_AGO}},
    "uncertain": {"metadata": {"creation_uncertain_at": NOW}},
    # The outcome is known: both are cleared.
    "cleared": {
        "metadata": {"mint_started_at": None, "creation_uncertain_at": None}
    },
}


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
        # What the rules read, so no factory draw decides a test: a
        # receipt, and a status no test depends on unless it names one.
        document_type=fields.pop(
            "document_type", OrderDocumentTypeEnum.RECEIPT
        ),
        status=fields.pop("status", OrderStatus.PROCESSING),
        **fields,
    )
    if carrier == "acs":
        AcsShipmentFactory(order=order, **_row(ACS_SHIPMENTS[voucher]))
    elif carrier == "boxnow":
        BoxNowShipmentFactory(order=order, **_row(BOXNOW_SHIPMENTS[voucher]))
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
            field: (_en(VOUCHER_DELIVERY_LOCKED), ORDER_FIELD_LOCKED)
            for field in API_ADDRESS_CHANGES
        }
        assert _stored(order) == STORED_ADDRESS

    @pytest.mark.parametrize("field", API_ADDRESS_CHANGES)
    def test_each_address_field_is_locked_on_its_own(self, field):
        order = _order("acs", "live")

        response = _patch(order, {field: API_ADDRESS_CHANGES[field]})

        assert _refusals(response) == {
            field: (_en(VOUCHER_DELIVERY_LOCKED), ORDER_FIELD_LOCKED)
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
            "The order has a courier voucher, so its delivery can't change: "
            "the address, the carrier and the delivery method. Cancel the "
            "voucher first (or contact the courier), then change it."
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
            greek = str(VOUCHER_DELIVERY_LOCKED)
        assert greek != _en(VOUCHER_DELIVERY_LOCKED)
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
            field: [(VOUCHER_DELIVERY_LOCKED, ORDER_FIELD_LOCKED)]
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

    def test_an_invoice_must_name_the_vat_id_first_and_alone(self):
        order = _order(None, None)

        form = admin_change_form(order, document_type="INVOICE")

        assert not form.is_valid()
        assert list(form.errors) == ["billing_vat_id"]

    def test_an_invoice_must_then_name_the_rest_of_the_identity(self):
        order = _order(None, None)

        form = admin_change_form(
            order, document_type="INVOICE", billing_vat_id=VAT_ID
        )

        assert not form.is_valid()
        assert sorted(form.errors) == [
            "billing_activity",
            "billing_company_name",
            "billing_tax_office",
        ]

    def test_an_invoice_needs_a_valid_greek_vat_id(self):
        order = _order(None, None)

        form = admin_change_form(
            order,
            document_type="INVOICE",
            billing_vat_id="094014202",
            billing_company_name="Acme ΑΕ",
            billing_tax_office="Α' Θεσσαλονίκης",
            billing_activity="Εμπόριο",
        )

        assert not form.is_valid()
        assert [
            str(e.message) for e in form.errors.as_data()["billing_vat_id"]
        ] == [_en("Enter a valid Greek VAT number (ΑΦΜ).")]

    def test_an_invoice_with_its_identity_saves_with_checkouts_values(self):
        """The ΑΦΜ without its prefix and the delivery address as the
        billing address, as checkout stores them."""
        order = _order(None, None)

        form = admin_change_form(
            order,
            document_type="INVOICE",
            billing_vat_id=f"EL{VAT_ID}",
            billing_company_name="Acme ΑΕ",
            billing_tax_office="Α' Θεσσαλονίκης",
            billing_activity="Εμπόριο",
        )

        assert form.is_valid(), form.errors
        form.save()
        order.refresh_from_db()
        assert (
            order.document_type,
            order.billing_vat_id,
            order.billing_street,
            order.billing_street_number,
            order.billing_city,
            order.billing_zipcode,
        ) == ("INVOICE", VAT_ID, "Εγνατίας", "7", "Θεσσαλονίκη", "54622")

    def test_a_pickup_point_invoice_names_the_companys_own_address(self):
        order = _order(None, None, shipping_kind=ShippingKind.PICKUP_POINT)

        form = admin_change_form(
            order,
            document_type="INVOICE",
            billing_vat_id=VAT_ID,
            billing_company_name="Acme ΑΕ",
            billing_tax_office="Α' Θεσσαλονίκης",
            billing_activity="Εμπόριο",
        )

        assert not form.is_valid()
        assert list(form.errors) == ["billing_street"]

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


#: A request for a voucher that may have reached the carrier, or whose
#: outcome is unknown: the voucher is not saved yet, and the address is
#: already on its way.
IN_FLIGHT = [
    ("acs", "claim"),
    ("acs", "expired_claim"),
    ("acs", "unknown"),
    ("acs", "canceled_claim"),
    ("acs", "canceled_unknown"),
    ("boxnow", "claim"),
    ("boxnow", "expired_claim"),
    ("boxnow", "uncertain"),
]
#: Nothing was sent: ACS's hold keeps a request back, and a BOX NOW creation
#: whose outcome is known has cleared its claim.
NOT_SENT = [("acs", "held"), ("boxnow", "cleared")]


class TestARequestInFlight:
    @pytest.mark.parametrize(("carrier", "state"), IN_FLIGHT)
    def test_the_api_locks_the_address(self, carrier, state):
        order = _order(carrier, state)

        response = _patch(order, API_ADDRESS_CHANGES)

        assert _refusals(response) == {
            field: (_en(VOUCHER_DELIVERY_LOCKED), ORDER_FIELD_LOCKED)
            for field in API_ADDRESS_CHANGES
        }
        assert _stored(order) == STORED_ADDRESS

    @pytest.mark.parametrize(("carrier", "state"), IN_FLIGHT)
    def test_the_admin_locks_the_address(self, carrier, state):
        order = _order(carrier, state)

        form = admin_change_form(order, **ADDRESS_CHANGES)

        assert not form.is_valid()
        assert sorted(form.errors) == sorted(ADDRESS_CHANGES)
        assert {
            e.code for found in form.errors.as_data().values() for e in found
        } == {ORDER_FIELD_LOCKED}

    @pytest.mark.parametrize(("carrier", "state"), NOT_SENT)
    def test_a_request_that_was_not_sent_locks_nothing(self, carrier, state):
        order = _order(carrier, state)

        response = _patch(order, {"city": "Πάτρα"})
        form = admin_change_form(order, city="Θεσσαλονίκη")

        assert response.status_code == 200, response.content
        assert form.is_valid(), form.errors


class TestTheCarrier:
    """The carrier and the delivery method are the voucher's too, and the
    lock finds a voucher whoever the order's provider is."""

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize(
        "change",
        [
            {"shipping_provider": ""},
            {"shipping_kind": ShippingKind.PICKUP_POINT.value},
        ],
    )
    def test_the_admin_cannot_change_them_under_a_voucher(
        self, carrier, change
    ):
        order = _order(carrier, "live")

        form = admin_change_form(order, **change)

        assert not form.is_valid()
        assert list(form.errors) == list(change)
        assert [
            (e.message, e.code)
            for e in form.errors.as_data()[next(iter(change))]
        ] == [(VOUCHER_DELIVERY_LOCKED, ORDER_FIELD_LOCKED)]

    def test_the_admin_cannot_switch_to_another_carrier_under_a_voucher(self):
        order = _order("acs", "live")
        other = ShippingProvider.objects.exclude(code="acs").first()

        form = admin_change_form(order, shipping_provider=other.pk)

        assert not form.is_valid()
        assert list(form.errors) == ["shipping_provider"]

    def test_a_canceled_voucher_frees_them(self):
        order = _order("acs", "canceled")
        other = ShippingProvider.objects.exclude(code="acs").first()

        form = admin_change_form(order, shipping_provider=other.pk)

        assert form.is_valid(), form.errors
        form.save()
        order.refresh_from_db()
        assert order.shipping_provider_id == other.pk

    def test_clearing_the_provider_in_one_save_cannot_open_the_address(self):
        """The two-save sequence: the first save is refused, so the second,
        which would have found no carrier, still meets the voucher."""
        order = _order("acs", "live")

        first = admin_change_form(order, shipping_provider="")
        second = admin_change_form(order, city="Πάτρα")

        assert not first.is_valid()
        order.refresh_from_db()
        assert order.shipping_provider.code == "acs"
        assert not second.is_valid()
        assert list(second.errors) == ["city"]

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_the_voucher_binds_the_order_without_a_provider(self, carrier):
        """An order whose provider was cleared by another path still has the
        carrier's voucher: the lock reads every carrier's shipment."""
        order = _order(carrier, "live")
        Order.objects.filter(pk=order.pk).update(shipping_provider=None)

        response = _patch(order, {"city": "Πάτρα"})
        form = admin_change_form(Order.objects.get(pk=order.pk), city="Πάτρα")

        assert list(_refusals(response)) == ["city"]
        assert not form.is_valid()
        assert list(form.errors) == ["city"]


#: The delivery fields the model requires: a blank one is refused by its
#: field before the order is judged.
REQUIRED_FIELDS = ["street", "city", "zipcode"]


class TestAClearedFieldKeepsTheLockReason:
    @pytest.mark.parametrize("field", REQUIRED_FIELDS)
    def test_the_admin_answers_the_lock_for_a_required_field(self, field):
        order = _order("acs", "live")

        form = admin_change_form(order, **{field: ""})

        assert not form.is_valid()
        assert [(e.message, e.code) for e in form.errors.as_data()[field]] == [
            (VOUCHER_DELIVERY_LOCKED, ORDER_FIELD_LOCKED)
        ]
        assert _stored(order) == STORED_ADDRESS

    @pytest.mark.parametrize("field", REQUIRED_FIELDS)
    def test_the_api_answers_the_lock_for_a_required_field(self, field):
        order = _order("acs", "live")

        response = _patch(order, {field: ""})

        assert _refusals(response) == {
            field: (_en(VOUCHER_DELIVERY_LOCKED), ORDER_FIELD_LOCKED)
        }
        assert _stored(order) == STORED_ADDRESS

    @pytest.mark.parametrize("field", REQUIRED_FIELDS)
    def test_without_a_voucher_the_field_keeps_its_own_error(self, field):
        order = _order("acs", None)

        form = admin_change_form(order, **{field: ""})
        response = _patch(order, {field: ""})

        assert [e.code for e in form.errors.as_data()[field]] == ["required"]
        assert _refusals(response) == {
            field: (_en("This field may not be blank."), "blank")
        }

    def test_a_field_that_may_be_blank_adds_its_error_to_the_lock(self):
        order = _order("acs", "live")

        form = admin_change_form(order, street_number="")

        assert not form.is_valid()
        assert [
            (str(e.message), e.code)
            for e in form.errors.as_data()["street_number"]
        ] == [
            (str(VOUCHER_DELIVERY_LOCKED), ORDER_FIELD_LOCKED),
            (
                str(
                    Order._meta.get_field("street_number").error_messages[
                        "blank"
                    ]
                ),
                "blank",
            ),
        ]


@pytest.fixture
def staff_client():
    user = get_user_model().objects.create_superuser(
        username="boss", email="boss@example.com", password="x"
    )
    client = Client()
    client.force_login(
        user, backend="tenant.auth_backends.PlatformStaffBackend"
    )
    return client


@pytest.mark.django_db(transaction=True)
def test_a_save_in_the_admin_holds_the_orders_row_lock(staff_client):
    """The carrier paths take the order row (``shipping.locks``) before they
    write a voucher. The admin's save holds it from before the order is read,
    so the voucher the form was judged against is the one it is written
    over."""
    order = _order("acs", None)
    schema = connection.schema_name
    probes: list[BaseException] = []
    worked: list[bool] = []

    def take_the_row_as_a_mint_does() -> None:
        with schema_context(schema), transaction.atomic():
            Order.objects.select_for_update(nowait=True).get(pk=order.pk)

    original = OrderAdmin.get_object

    def read_with_a_probe(self, request, object_id, from_field=None):
        found = original(self, request, object_id, from_field)
        in_thread(take_the_row_as_a_mint_does, probes).finish(WAIT)
        worked.append(True)
        return found

    with patch.object(OrderAdmin, "get_object", read_with_a_probe):
        response = staff_client.post(
            reverse("admin:order_order_change", args=[order.pk]), {}
        )

    assert response.status_code == 200
    assert worked == [True]
    assert [type(error) for error in probes] == [OperationalError]
