"""INVOICE checkout with full company requisites, end to end through
the offline order-creation service: Order columns populated, read-side
serializer exposure, invoice buyer snapshot."""

from __future__ import annotations

from decimal import Decimal

import pytest
from djmoney.money import Money

from cart.factories import CartFactory, CartItemFactory
from country.factories import CountryFactory
from order.accounting.invoicing import (
    _buyer_snapshot,
)
from order.checkout.service import CheckoutService
from order.serializers.order import OrderSerializer
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from tests.utils.checkout import priced
from tests.utils.legal import checkout_acceptance
from tests.utils.shipping import enable_rate
from user.factories import UserAccountFactory
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db

BILLING_FIELDS = {
    "document_type": "INVOICE",
    "billing_vat_id": "123456783",
    "billing_country": "GR",
    "billing_company_name": "Example IKE",
    "billing_tax_office": "Α' Αθηνών",
    "billing_activity": "Retail trade",
    "billing_street": "Stadiou",
    "billing_street_number": "5",
    "billing_city": "Piraeus",
    "billing_zipcode": "18531",
}


@pytest.fixture
def checkout():
    user = UserAccountFactory()
    country = CountryFactory()
    # A ShippingRate is per-country now — this ad-hoc country has none
    # until this call.
    enable_rate(country)
    cart = CartFactory(user=user)
    cart.items.all().delete()
    product = ProductFactory(
        stock=10,
        price=Money(Decimal(100), "EUR"),
        discount_percent=Decimal(0),
        vat=VatFactory(value=0),
        active=True,
    )
    CartItemFactory(cart=cart, product=product, quantity=1)
    pay_way = PayWayFactory(
        settlement=PaySettlement.COURIER_CASH,
        cost=Money(Decimal(0), "EUR"),
        free_threshold=Money(Decimal(0), "EUR"),
    )
    shipping_address = {
        "first_name": "Maria",
        "last_name": "Papadopoulou",
        "email": "maria@example.com",
        "street": "Ermou",
        "street_number": "1",
        "city": "Athens",
        "zipcode": "10563",
        "country_id": country.alpha_2,
        "phone": "+306900000000",
        "shipping_kind": "home_delivery",
        **BILLING_FIELDS,
    }
    return {
        "user": user,
        "cart": cart,
        "pay_way": pay_way,
        "shipping_address": shipping_address,
    }


class TestInvoiceFieldsFlow:
    def test_billing_fields_snapshot_onto_order(self, checkout):
        order = CheckoutService.create_order_from_cart(
            **priced(
                legal_acceptance=checkout_acceptance(),
                cart=checkout["cart"],
                shipping_address=checkout["shipping_address"],
                pay_way=checkout["pay_way"],
                user=checkout["user"],
            )
        )

        order.refresh_from_db()
        assert order.document_type == "INVOICE"
        assert order.billing_vat_id == "123456783"
        assert order.billing_company_name == "Example IKE"
        assert order.billing_tax_office == "Α' Αθηνών"
        assert order.billing_activity == "Retail trade"
        assert order.billing_street == "Stadiou"
        assert order.billing_street_number == "5"
        assert order.billing_city == "Piraeus"
        assert order.billing_zipcode == "18531"

    def test_read_serializer_exposes_billing_block(self, checkout):
        order = CheckoutService.create_order_from_cart(
            **priced(
                legal_acceptance=checkout_acceptance(),
                cart=checkout["cart"],
                shipping_address=checkout["shipping_address"],
                pay_way=checkout["pay_way"],
                user=checkout["user"],
            )
        )

        data = OrderSerializer(order).data
        assert data["billing_vat_id"] == "123456783"
        assert data["billing_company_name"] == "Example IKE"
        assert data["billing_tax_office"] == "Α' Αθηνών"

    def test_buyer_snapshot_is_the_retail_customer_not_a_company(
        self, checkout
    ):
        """The platform issues no invoice (AADE decision Α.1128/2025): the
        snapshot its receipts and credit documents render carries the
        customer's name and address, never the company requisites that
        staff read from the order when they issue the invoice in timologio."""
        order = CheckoutService.create_order_from_cart(
            **priced(
                legal_acceptance=checkout_acceptance(),
                cart=checkout["cart"],
                shipping_address=checkout["shipping_address"],
                pay_way=checkout["pay_way"],
                user=checkout["user"],
            )
        )

        snapshot = _buyer_snapshot(order)

        assert snapshot["name"]
        assert snapshot["address_line_1"]
        for key in ("company_name", "vat_id", "tax_office", "activity"):
            assert key not in snapshot
        # The company requisites stay on the order for staff.
        assert order.billing_company_name == "Example IKE"
        assert order.billing_vat_id == "123456783"
