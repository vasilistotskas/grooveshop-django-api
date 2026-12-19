"""Unit tests for ``order.checkout.billing.billing_fields``."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from order.checkout.billing import (
    BillingCountryInvalid,
    InvoiceDetailsRefused,
    billing_fields,
    invoice_details,
    normalise_billing_country,
)
from order.models.order import Order

_DELIVERY = {
    "street": "Ermou",
    "street_number": "10",
    "city": "Athens",
    "zipcode": "10563",
}

_INVOICE_BASE = {
    **_DELIVERY,
    "document_type": "INVOICE",
    "billing_vat_id": "123456783",
    "billing_country": "GR",
    "billing_company_name": "Example IKE",
    "billing_tax_office": "Α' Αθηνών",
    "billing_activity": "Retail trade",
}


def test_receipt_blanks_all_nine_billing_fields():
    result = billing_fields(
        {
            **_INVOICE_BASE,
            "document_type": "RECEIPT",
            "billing_street": "Stadiou",
            "billing_street_number": "5",
            "billing_city": "Athens",
            "billing_zipcode": "10562",
        },
        pickup=False,
    )

    assert set(result) == set(Order.BILLING_FIELDS)
    assert all(value == "" for value in result.values())


def test_invoice_without_billing_street_copies_delivery_address():
    with patch("order.checkout.billing.features.feature_on", return_value=True):
        result = billing_fields(_INVOICE_BASE, pickup=False)

    assert result == {
        "billing_vat_id": "123456783",
        "billing_country": "GR",
        "billing_company_name": "Example IKE",
        "billing_tax_office": "Α' Αθηνών",
        "billing_activity": "Retail trade",
        "billing_street": "Ermou",
        "billing_street_number": "10",
        "billing_city": "Athens",
        "billing_zipcode": "10563",
    }


def test_pickup_invoice_without_street_raises_on_billing_street():
    with (
        patch("order.checkout.billing.features.feature_on", return_value=True),
        pytest.raises(InvoiceDetailsRefused) as exc_info,
    ):
        billing_fields(_INVOICE_BASE, pickup=True)

    assert exc_info.value.code == "required"
    assert set(exc_info.value.errors) == {"billing_street"}


def test_invoice_with_feature_off_raises_invoicing_disabled():
    with (
        patch("order.checkout.billing.features.feature_on", return_value=False),
        pytest.raises(InvoiceDetailsRefused) as exc_info,
    ):
        billing_fields(_INVOICE_BASE, pickup=False)

    assert exc_info.value.code == "invoicing_disabled"
    assert set(exc_info.value.errors) == {"document_type"}


def test_invoice_details_need_no_feature_gate():
    """The gate is checkout's: an edit of a placed invoice is judged on its
    details alone."""
    with patch(
        "order.checkout.billing.features.feature_on", return_value=False
    ):
        result = invoice_details(_INVOICE_BASE, pickup=False)

    assert result["billing_vat_id"] == "123456783"


def test_invoice_details_store_the_vat_id_without_its_prefix():
    result = invoice_details(
        {**_INVOICE_BASE, "billing_vat_id": "EL123456783"}, pickup=False
    )

    assert result["billing_vat_id"] == "123456783"


def test_invoice_details_refuse_an_invalid_vat_id_alone_with_its_code():
    with pytest.raises(InvoiceDetailsRefused) as exc_info:
        invoice_details(
            {**_INVOICE_BASE, "billing_vat_id": "123456789"}
            | {"billing_company_name": ""},
            pickup=False,
        )

    assert exc_info.value.code == "vat_id_invalid"
    assert set(exc_info.value.errors) == {"billing_vat_id"}


def test_invoice_details_refuse_a_missing_vat_id_alone():
    with pytest.raises(InvoiceDetailsRefused) as exc_info:
        invoice_details(
            {**_INVOICE_BASE, "billing_vat_id": ""}
            | {"billing_company_name": ""},
            pickup=False,
        )

    assert exc_info.value.code == "vat_id_required"
    assert set(exc_info.value.errors) == {"billing_vat_id"}


def test_invoice_details_store_the_billing_country_uppercase():
    result = invoice_details(
        {**_INVOICE_BASE, "billing_country": " gr "}, pickup=False
    )

    assert result["billing_country"] == "GR"


@pytest.mark.parametrize("country", ["12", "G", "GRC", "G1"])
def test_invoice_details_refuse_a_billing_country_checkout_refuses(country):
    with pytest.raises(InvoiceDetailsRefused) as exc_info:
        invoice_details(
            {**_INVOICE_BASE, "billing_country": country}, pickup=False
        )

    assert exc_info.value.code == "country_code_invalid"
    assert set(exc_info.value.errors) == {"billing_country"}


def test_a_blank_billing_country_stays_blank():
    assert normalise_billing_country("") == ""
    with pytest.raises(BillingCountryInvalid):
        normalise_billing_country("1")


@pytest.mark.parametrize(
    ("delivery", "billing_field", "length"),
    [
        ("city", "billing_city", 100),
        ("street_number", "billing_street_number", 50),
        ("zipcode", "billing_zipcode", 20),
    ],
)
def test_a_copied_address_longer_than_its_billing_field_is_a_field_error(
    delivery, billing_field, length
):
    with pytest.raises(InvoiceDetailsRefused) as exc_info:
        invoice_details(
            {**_INVOICE_BASE, delivery: "x" * (length + 1)}, pickup=False
        )

    assert exc_info.value.code == "max_length"
    assert set(exc_info.value.errors) == {billing_field}


def test_a_copied_address_that_fits_its_billing_field_is_stored():
    result = invoice_details({**_INVOICE_BASE, "city": "x" * 100}, pickup=False)

    assert result["billing_city"] == "x" * 100
