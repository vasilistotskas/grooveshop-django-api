"""Every order write path applies ``country.address``.

Prod order #316 (webside, ACS home delivery) was accepted with street
"1", street number "70300" and a non-numeric postcode; ACS then refused
the voucher. Checkout (the create serializer), an owner's PUT/PATCH
(``OrderWriteSerializer``) and the admin (``Order.clean``) must all
reject it — the last two only when the address is actually changed, so
an unrelated edit of an old order is not blocked.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError

from country.factories import CountryFactory
from order.factories.order import OrderFactory
from order.serializers.order_create import OrderCreateFromCartSerializer
from order.serializers.order_write import OrderWriteSerializer
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from region.factories import RegionFactory
from tests.utils.checkout import UNQUOTED, UNQUOTED_DIGEST
from tests.utils.legal import UNJUDGED_LEGAL_DOCUMENTS

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


@pytest.fixture
def greece():
    """Greece with its Google format set here, so these tests do not
    depend on what the migration seed holds for it."""
    country = CountryFactory(alpha_2="GR", alpha_3="GRC")
    country.postal_code_pattern = r"\d{3} ?\d{2}"
    country.postal_code_example = "151 24"
    country.save()
    return country


def _create_payload(**overrides):
    pay_way = PayWayFactory(settlement=PaySettlement.ONLINE, active=True)
    # GR has real seeded districts, so a region is required now — any
    # one attached to GR satisfies that; the tests below aren't
    # exercising region selection itself.
    region = RegionFactory(country_id="GR")
    data = {
        "pay_way_id": pay_way.id,
        "terms_accepted": True,
        "legal_documents": UNJUDGED_LEGAL_DOCUMENTS,
        # The serializer checks the shape alone; no quote is compared here.
        "expected_total": UNQUOTED,
        "expected_cart_digest": UNQUOTED_DIGEST,
        "first_name": "Jane",
        "last_name": "Doe",
        "email": "jane@example.com",
        "street": "Εγνατίας",
        "street_number": "12",
        "city": "Θεσσαλονίκη",
        "zipcode": "54622",
        "country_id": "GR",
        "region_id": region.alpha,
        "phone": "+306900000001",
    }
    data.update(overrides)
    return data


class TestCheckoutSerializer:
    def test_order_316_is_rejected_field_by_field(self, greece):
        serializer = OrderCreateFromCartSerializer(
            data=_create_payload(
                street="1", street_number="70300", zipcode="ΑΒΓΔ"
            )
        )

        assert not serializer.is_valid()
        assert set(serializer.errors) == {"street", "street_number", "zipcode"}

    def test_postcode_is_stored_normalised(self, greece):
        serializer = OrderCreateFromCartSerializer(
            data=_create_payload(zipcode=" 546  22 ")
        )

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["zipcode"] == "546 22"

    def test_an_unknown_country_is_a_field_error(self, greece):
        serializer = OrderCreateFromCartSerializer(
            data=_create_payload(country_id="QQ")
        )

        assert not serializer.is_valid()
        assert "country_id" in serializer.errors

    def test_a_street_without_a_number_is_refused_on_the_street(self, greece):
        payload = _create_payload()
        del payload["street_number"]

        serializer = OrderCreateFromCartSerializer(data=payload)

        assert not serializer.is_valid()
        assert set(serializer.errors) == {"street"}
        assert serializer.errors["street"][0].code == "street_number_missing"

    @pytest.mark.parametrize("number", [None, "", "  "])
    def test_one_street_line_is_split(self, greece, number):
        payload = _create_payload(street="Εγνατίας 12Α")
        payload.pop("street_number")
        if number is not None:
            payload["street_number"] = number

        serializer = OrderCreateFromCartSerializer(data=payload)

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["street"] == "Εγνατίας"
        assert serializer.validated_data["street_number"] == "12Α"

    @pytest.mark.parametrize(("length", "valid"), [(50, True), (51, False)])
    def test_a_split_number_has_the_fields_length_limit(
        self, greece, length, valid
    ):
        payload = _create_payload(street="Εγνατίας " + "1" * length)
        payload.pop("street_number")

        serializer = OrderCreateFromCartSerializer(data=payload)

        assert serializer.is_valid() is valid, serializer.errors
        if valid:
            assert serializer.validated_data["street_number"] == "1" * length
        else:
            assert set(serializer.errors) == {"street"}
            assert serializer.errors["street"][0].code == "max_length"

    def test_a_sent_number_is_kept_as_sent(self, greece):
        serializer = OrderCreateFromCartSerializer(
            data=_create_payload(street="Εγνατίας 12", street_number="14")
        )

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["street"] == "Εγνατίας 12"
        assert serializer.validated_data["street_number"] == "14"

    def test_a_line_ending_in_a_postcode_is_refused_on_the_street(self, greece):
        payload = _create_payload(street="Εγνατίας 54622")
        payload.pop("street_number")

        serializer = OrderCreateFromCartSerializer(data=payload)

        assert not serializer.is_valid()
        assert set(serializer.errors) == {"street"}
        assert (
            serializer.errors["street"][0].code == "street_number_is_postcode"
        )

    def test_an_invoice_copies_the_split_line(self, greece, settings):
        with patch(
            "order.checkout.billing.features.feature_on", return_value=True
        ):
            payload = _create_payload(
                street="Εγνατίας 12",
                document_type="INVOICE",
                billing_vat_id="094014201",
                billing_company_name="Acme ΑΕ",
                billing_tax_office="Α' Θεσσαλονίκης",
                billing_activity="Εμπόριο",
            )
            payload.pop("street_number")
            serializer = OrderCreateFromCartSerializer(data=payload)

            assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["billing_street"] == "Εγνατίας"
        assert serializer.validated_data["billing_street_number"] == "12"


class TestOwnerEdit:
    def test_changing_the_postcode_to_an_invalid_one_is_rejected(self, greece):
        order = OrderFactory(country=greece, zipcode="54622", num_order_items=0)

        serializer = OrderWriteSerializer(
            order, data={"zipcode": "ΑΒΓΔ"}, partial=True
        )

        assert not serializer.is_valid()
        assert "zipcode" in serializer.errors

    def test_an_edit_that_leaves_an_old_bad_address_alone_passes(self, greece):
        order = OrderFactory(country=greece, zipcode="ΑΒΓΔ", num_order_items=0)

        serializer = OrderWriteSerializer(
            order, data={"customer_notes": "ring twice"}, partial=True
        )

        assert serializer.is_valid(), serializer.errors


class TestAdminClean:
    def test_changing_the_address_to_an_invalid_one_is_rejected(self, greece):
        order = OrderFactory(
            country=greece,
            street="Εγνατίας",
            street_number="12",
            zipcode="54622",
            num_order_items=0,
        )
        order.zipcode = "ΑΒΓΔ"

        with pytest.raises(ValidationError) as excinfo:
            order.clean()

        assert "zipcode" in excinfo.value.message_dict

    def test_an_unrelated_save_of_an_old_bad_order_is_not_blocked(self, greece):
        order = OrderFactory(
            country=greece,
            street="1",
            street_number="70300",
            zipcode="ΑΒΓΔ",
            num_order_items=0,
        )
        order.customer_notes = "called the customer"

        order.clean()

    def test_fixing_the_address_normalises_the_postcode(self, greece):
        order = OrderFactory(
            country=greece,
            street="1",
            street_number="70300",
            zipcode="ΑΒΓΔ",
            num_order_items=0,
        )
        order.street = "Εγνατίας"
        order.street_number = "12"
        order.zipcode = " 703  00 "

        order.clean()

        assert order.zipcode == "703 00"
