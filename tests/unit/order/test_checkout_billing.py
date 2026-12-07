"""Unit tests for ``order.checkout.billing.billing_fields``."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from order.checkout.billing import InvoiceDetailsRefused, billing_fields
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
