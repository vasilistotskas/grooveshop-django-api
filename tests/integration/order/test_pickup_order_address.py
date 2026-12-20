"""A pickup-point order is delivered to the point (#642).

The buyer's own street, number, city and postcode are not needed to
deliver to a locker or a station, and a retail receipt needs no buyer
address (Law 4308/2014 art. 12 par. 2, as amended by Law 5222/2025 art.
238). So order creation does not require them for a pickup point, and
stores the point's address from the carrier's catalogue as the order's
delivery address: the one snapshot the receipt, the ACS voucher and the
order page read. Name, email and phone stay required.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.urls import reverse

from order.models.order import Order
from region.factories import RegionFactory
from shipping.models import ShippingProvider
from shipping_acs.factories import AcsStationFactory
from tests.utils.checkout import UNQUOTED, UNQUOTED_DIGEST
from tests.utils.checkout_quote import _checkout
from tests.utils.legal import shown_legal_documents
from tests.utils.locker_orders import (
    BUYER,
    HOME,
    default_compartment_size,
    order_serializer,
    post_locker_order,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("checkout_legal_documents"),
]


@pytest.mark.usefixtures("boxnow_live_network")
class TestALockerOnBoxNowsLiveNetwork:
    """The size check at the endpoints, unmocked: a medium cart (the
    store's default size, its products carry no dimensions)."""

    @staticmethod
    def _quote(checkout):
        return checkout.client.post(
            reverse("cart-quote"),
            {
                **BUYER,
                "country_id": checkout.country.alpha_2,
                "pay_way_id": checkout.pay_way.id,
                "shipping_kind": "pickup_point",
                "shipping_provider_code": "boxnow",
                "boxnow_locker_id": "4",
            },
            format="json",
            HTTP_X_CART_ID=str(checkout.cart.uuid),
        )

    @pytest.mark.parametrize(
        ("sizes", "code"),
        [
            ([1, 3], "pickup_point_too_small"),
            ([], "pickup_point_size_unknown"),
        ],
    )
    def test_the_quote_names_why_the_locker_is_refused(
        self, locker_checkout, sizes, code
    ):
        default_compartment_size(2)
        locker_checkout.locker.compartment_sizes = sizes
        locker_checkout.locker.save()

        response = self._quote(locker_checkout)

        assert response.status_code == 400, response.content
        assert response.json()["code"] == response.json()["reason"] == code

    def test_order_creation_refuses_a_locker_of_unknown_sizes(
        self, locker_checkout
    ):
        default_compartment_size(2)
        locker_checkout.locker.compartment_sizes = []
        locker_checkout.locker.save()

        response = locker_checkout.client.post(
            reverse("order-list"),
            {
                **BUYER,
                "country_id": locker_checkout.country.alpha_2,
                "pay_way_id": locker_checkout.pay_way.id,
                "terms_accepted": True,
                "legal_documents": shown_legal_documents(),
                "shipping_kind": "pickup_point",
                "shipping_provider_code": "boxnow",
                "boxnow_locker_id": "4",
                "expected_total": UNQUOTED,
                "expected_cart_digest": UNQUOTED_DIGEST,
            },
            format="json",
            HTTP_X_CART_ID=str(locker_checkout.cart.uuid),
        )

        assert response.status_code == 400, response.content
        body = response.json()
        assert body["code"] == "pickup_point_size_unknown"
        assert body["fields"]["boxnowLockerId"][0]["code"] == (
            "pickup_point_size_unknown"
        )
        assert not Order.objects.exists()

    def test_a_locker_with_the_carts_size_is_quoted(self, locker_checkout):
        default_compartment_size(2)

        response = self._quote(locker_checkout)

        assert response.status_code == 200, response.content


class TestALockerOrder:
    def test_needs_no_address_of_the_buyer(self, locker_checkout):
        response = post_locker_order(locker_checkout)

        assert response.status_code == 201, response.content
        order = Order.objects.get()
        assert (
            order.street,
            order.street_number,
            order.city,
            order.zipcode,
        ) == ("Ermou", "12", "Athens", "105 63")
        assert (order.first_name, order.email) == ("Eleni", BUYER["email"])

    def test_keeps_the_lockers_address_not_the_buyers(self, locker_checkout):
        response = post_locker_order(locker_checkout, **HOME)

        assert response.status_code == 201, response.content
        order = Order.objects.get()
        assert (order.street, order.street_number) == ("Ermou", "12")
        assert order.city == "Athens"

    def test_needs_no_region(self, locker_checkout):
        RegionFactory(country=locker_checkout.country)

        response = post_locker_order(locker_checkout)

        assert response.status_code == 201, response.content

    def test_keeps_none_of_the_buyers_address(self, locker_checkout):
        region = RegionFactory(country=locker_checkout.country)

        response = post_locker_order(
            locker_checkout,
            region_id=region.alpha,
            floor="SECOND_FLOOR",
            location_type="HOME",
            address_line_2="3ος όροφος, διαμ. 4",
        )

        assert response.status_code == 201, response.content
        order = Order.objects.get()
        assert order.region_id is None
        assert (order.floor, order.location_type) == ("", "")
        assert order.address_line_2 == ""

    def test_a_region_that_does_not_exist_is_not_kept(self, locker_checkout):
        response = post_locker_order(locker_checkout, region_id="XX")

        assert response.status_code == 201, response.content
        assert Order.objects.get().region_id is None

    def test_a_locker_in_another_country_is_refused(self, locker_checkout):
        locker_checkout.locker.country_code = "CY"
        locker_checkout.locker.save()

        response = post_locker_order(locker_checkout)

        assert response.status_code == 400, response.content
        assert response.json()["fields"]["boxnowLockerId"][0]["code"] == (
            "pickup_point_in_another_country"
        )
        assert not Order.objects.exists()

    def test_still_needs_the_buyers_name_email_and_phone(self, locker_checkout):
        response = post_locker_order(
            locker_checkout, first_name="", email="", phone=""
        )

        assert response.status_code == 400, response.content
        assert {"firstName", "email", "phone"} <= set(response.json()["fields"])


class TestAStationOrder:
    @pytest.fixture
    def acs(self):
        ShippingProvider.objects.filter(code="acs").update(is_active=True)
        country = _checkout().country
        return country, AcsStationFactory(
            external_id="ATH01",
            branch_code="12",
            address_line_1="Ιπποκράτους 33",
            city="Αθήνα",
            postal_code="10680",
            country_code=country.alpha_2,
        )

    def test_takes_the_exact_stations_address(self, acs):
        country, _station = acs
        AcsStationFactory(
            external_id="ATH01",
            branch_code="",
            address_line_1="Another branch 1",
            country_code=country.alpha_2,
        )

        serializer = order_serializer(
            country=country,
            shipping_kind="pickup_point",
            shipping_provider_code="acs",
            acs_station_external_id="ATH01",
            acs_station_branch="12",
        )

        assert serializer.is_valid(), serializer.errors
        data = serializer.validated_data
        assert (
            data["street"],
            data["street_number"],
            data["city"],
            data["zipcode"],
        ) == ("Ιπποκράτους", "33", "Αθήνα", "10680")

    def test_a_line_that_does_not_split_is_kept_whole(self, acs):
        country, station = acs
        station.address_line_1 = "Πειραιώς 193, Πετράλωνα"
        station.save()

        serializer = order_serializer(
            country=country,
            shipping_kind="pickup_point",
            shipping_provider_code="acs",
            acs_station_external_id="ATH01",
            acs_station_branch="12",
        )

        assert serializer.is_valid(), serializer.errors
        data = serializer.validated_data
        assert (data["street"], data["street_number"]) == (
            "Πειραιώς 193, Πετράλωνα",
            "",
        )

    def test_a_station_in_another_country_is_refused(self, acs):
        country, station = acs
        station.country_code = "CY"
        station.save()

        with patch("shipping.services.ShippingService.active_rate") as gate:
            serializer = order_serializer(
                country=country,
                shipping_kind="pickup_point",
                shipping_provider_code="acs",
                acs_station_external_id="ATH01",
                acs_station_branch="12",
            )

            assert not serializer.is_valid()
        error = serializer.errors["acs_station_external_id"][0]
        assert error.code == "pickup_point_in_another_country"
        # No resync can change a country.
        gate.assert_not_called()

    def test_without_a_station_is_refused_on_the_station(self, acs):
        country, _station = acs

        serializer = order_serializer(
            country=country,
            shipping_kind="pickup_point",
            shipping_provider_code="acs",
        )

        assert not serializer.is_valid()
        error = serializer.errors["acs_station_external_id"][0]
        assert error.code == "pickup_point_required"


class TestALockerOrderWithoutALocker:
    def test_is_refused_on_the_locker_as_a_station_order_is(self):
        """The one rule for every carrier (``_deliver_to_pickup_point``),
        not a BoxNow rule of the serializer's own."""
        ShippingProvider.objects.filter(code="boxnow").update(is_active=True)
        country = _checkout().country

        serializer = order_serializer(
            country=country,
            shipping_kind="pickup_point",
            shipping_provider_code="boxnow",
        )

        assert not serializer.is_valid()
        error = serializer.errors["boxnow_locker_id"][0]
        assert error.code == "pickup_point_required"


class TestAHomeDelivery:
    def test_still_needs_the_buyers_address(self):
        country = _checkout().country

        serializer = order_serializer(
            country=country, shipping_kind="home_delivery"
        )

        assert not serializer.is_valid()
        assert {"street", "city", "zipcode"} <= set(serializer.errors)
        assert serializer.errors["street"][0].code == "required"

    def test_without_a_kind_is_one(self):
        country = _checkout().country

        serializer = order_serializer(country=country)

        assert not serializer.is_valid()
        assert {"street", "city", "zipcode"} <= set(serializer.errors)


def test_an_invoice_to_a_locker_names_the_company_address(locker_checkout):
    with patch("order.checkout.billing.features.feature_on", return_value=True):
        serializer = order_serializer(
            country=locker_checkout.country,
            shipping_kind="pickup_point",
            shipping_provider_code="boxnow",
            boxnow_locker_id="4",
            document_type="INVOICE",
            billing_vat_id="094014201",
            billing_company_name="Acme ΑΕ",
            billing_tax_office="Α' Αθηνών",
            billing_activity="Εμπόριο",
        )

        assert not serializer.is_valid()
    assert "billing_street" in serializer.errors
