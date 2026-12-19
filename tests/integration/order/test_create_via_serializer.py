"""Tests for R4-D4: OrderViewSet.create() validates via serializer.

Verifies that:
1. Fields forbidden by the schema (e.g. unknown keys) are rejected.
2. Cross-field validation (email disposable, B2B invoice, BoxNow) runs.
3. Online and offline pay ways both go through the serializer.
4. The floor/place/location_type optional fields added to
   OrderCreateFromCartSerializer are accepted without error.
"""

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from core.enum import FloorChoicesEnum, LocationChoicesEnum
from country.factories import CountryFactory
from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import Order
from order.serializers.order_create import OrderCreateFromCartSerializer
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory, PayWayShippingExclusionFactory
from product.factories.product import ProductFactory
from region.factories import RegionFactory
from shipping.models import ShippingProvider
from shipping_boxnow.factories import BoxNowLockerFactory
from tests.utils.checkout import UNQUOTED, UNQUOTED_DIGEST, quoted_body
from tests.utils.legal import shown_legal_documents
from tests.utils.shipping import enable_rate
from user.factories.account import UserAccountFactory

User = get_user_model()


pytestmark = [
    pytest.mark.usefixtures("checkout_legal_documents"),
]


@pytest.mark.django_db
class TestOrderCreateSerializerValidation(APITestCase):
    """OrderCreateFromCartSerializer validates the create payload."""

    def setUp(self):
        super().setUp()
        self.user = UserAccountFactory()
        self.pay_way = PayWayFactory(
            provider_code="stripe",
            settlement=PaySettlement.ONLINE,
            active=True,
        )
        self.country = CountryFactory()
        self.region = RegionFactory(country=self.country)
        self.product = ProductFactory(
            active=True, stock=10, num_images=0, num_reviews=0
        )
        self.cart = CartFactory(user=self.user)
        CartItemFactory(cart=self.cart, product=self.product, quantity=1)
        self.create_url = reverse("order-list")

    def _base_data(self, **overrides):
        data = {
            "pay_way_id": self.pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
            "first_name": "John",
            "last_name": "Doe",
            "email": "john@example.com",
            "street": "Main St",
            "street_number": "1",
            "city": "Athens",
            "zipcode": "11234",
            "country_id": self.country.alpha_2,
            "region_id": self.region.alpha,
            "phone": "+306900000000",
            # Validated as a shape here; nothing is priced.
            "expected_total": {"amount": 1000, "currency": "EUR"},
            "expected_cart_digest": UNQUOTED_DIGEST,
        }
        data.update(overrides)
        return data

    def _address_payload(self, **overrides):
        data = {
            "pay_way_id": self.pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
            "first_name": "Jane",
            "last_name": "Doe",
            "email": "jane@example.com",
            "street": "Oak Avenue",
            "street_number": "12",
            "city": "Piraeus",
            "zipcode": "18534",
            "country_id": self.country.alpha_2,
            # ``setUp`` gives this ad-hoc country a real region
            # (``self.region``), so one is required now.
            "region_id": self.region.alpha,
            "phone": "+306900000001",
            "expected_total": {"amount": 1000, "currency": "EUR"},
            "expected_cart_digest": UNQUOTED_DIGEST,
        }
        data.update(overrides)
        return data

    def test_serializer_accepts_optional_address_fields(self):
        """floor and location_type are optional — and are their enums.

        This case used to pass "3" and "home". Both are values the
        MODEL's ``choices`` reject and the generated OpenAPI read schema
        cannot express, so an order carrying them failed the
        storefront's own response parsing: ``/account/orders`` rendered
        "an error occurred" for every order in the page. Sample values,
        not an intention — the storefront offers a select of enum
        members and has never sent anything else.
        """
        serializer = OrderCreateFromCartSerializer(
            data=self._address_payload(
                floor=FloorChoicesEnum.THIRD_FLOOR,
                location_type=LocationChoicesEnum.HOME,
            )
        )
        assert serializer.is_valid(), serializer.errors

    def test_serializer_allows_both_to_be_omitted_or_blank(self):
        """The model default is "", which is not an enum member."""
        for payload in ({}, {"floor": "", "location_type": ""}):
            with self.subTest(payload=payload):
                serializer = OrderCreateFromCartSerializer(
                    data=self._address_payload(**payload)
                )
                assert serializer.is_valid(), serializer.errors

    def test_serializer_rejects_free_text_floor_and_location(self):
        """A write the read path cannot serialize must not be accepted.

        Postgres does not enforce ``choices`` and this serializer used a
        bare CharField, so anything at all could be stored and then
        break its own order page. ``OrderWriteSerializer`` — a
        ModelSerializer — has always validated these; the two write
        paths simply disagreed.
        """
        for field, value in (("floor", "3"), ("location_type", "home")):
            with self.subTest(field=field):
                serializer = OrderCreateFromCartSerializer(
                    data=self._address_payload(**{field: value})
                )
                assert not serializer.is_valid()
                assert field in serializer.errors

    def test_serializer_rejects_invalid_email(self):
        """validate_email blocks malformed email addresses."""
        # A syntactically invalid email (no @ domain) must always fail.
        data = self._base_data(email="notanemail")
        serializer = OrderCreateFromCartSerializer(data=data)
        assert not serializer.is_valid()
        assert "email" in serializer.errors

    def test_serializer_requires_pay_way_id(self):
        """pay_way_id is required."""
        data = self._base_data()
        del data["pay_way_id"]
        serializer = OrderCreateFromCartSerializer(data=data)
        assert not serializer.is_valid()
        assert "pay_way_id" in serializer.errors

    def test_serializer_invoice_requires_billing_vat_id(self):
        """document_type=INVOICE without billing_vat_id fails validation."""
        data = self._base_data(
            document_type="INVOICE",
            billing_vat_id="",
        )
        # Setting is imported inside validate() so we patch at the source.
        with patch(
            "extra_settings.models.Setting.get",
            side_effect=lambda k, default=None: (
                True if k == "B2B_INVOICING_ENABLED" else default
            ),
        ):
            serializer = OrderCreateFromCartSerializer(data=data)
            assert not serializer.is_valid()
            assert "billing_vat_id" in serializer.errors

    def test_serializer_billing_vat_id_strips_el_prefix(self):
        """validate_billing_vat_id normalises 'EL123456783' → '123456783'.

        Asserted under INVOICE — a RECEIPT deliberately blanks the
        buyer tax identity (no smuggled company block on retail
        receipts), so normalisation is only observable here.
        """
        data = self._base_data(
            document_type="INVOICE",
            billing_vat_id="EL123456783",
            # An INVOICE must name the counterparty; this test is
            # about the tax-id prefix.
            billing_company_name="Acme MON IKE",
            billing_tax_office="Alpha Athinon",
            billing_activity="Retail trade",
        )
        serializer = OrderCreateFromCartSerializer(data=data)
        serializer.is_valid()
        assert serializer.validated_data.get("billing_vat_id") == "123456783"

    def test_serializer_pickup_point_requires_provider_code(self):
        """A pickup_point order with no shipping_provider_code is rejected
        — otherwise the service-layer locker/station validation is skipped
        and the order is created with no provider and silently never
        ships."""
        data = self._base_data(shipping_kind="pickup_point")
        data.pop("shipping_provider_code", None)
        serializer = OrderCreateFromCartSerializer(data=data)
        assert not serializer.is_valid()
        assert "shipping_provider_code" in serializer.errors

    def test_serializer_rejects_inactive_shipping_provider(self):
        """An explicit provider code that is inactive (master switch off)
        is rejected even if a stale client still sends it. The reseed
        fixture seeds ``acs`` with is_active=False."""
        data = self._base_data(
            shipping_provider_code="acs", shipping_kind="home_delivery"
        )
        serializer = OrderCreateFromCartSerializer(data=data)
        assert not serializer.is_valid()
        assert "shipping_provider_code" in serializer.errors

    def test_serializer_accepts_active_shipping_provider(self):
        """An active provider code passes the master-switch re-check."""

        ShippingProvider.objects.filter(code="acs").update(is_active=True)
        data = self._base_data(
            shipping_provider_code="acs", shipping_kind="home_delivery"
        )
        serializer = OrderCreateFromCartSerializer(data=data)
        assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
class TestOrderCreateBothFlowsViaSerializer(APITestCase):
    """Both payment flows use serializer validation before routing."""

    def setUp(self):
        super().setUp()
        # These tests run outside any tenant context (public schema),
        # where stripe_credentials() has no fallback at all — provide a
        # stand-in tenant key so a "stripe" pay-way is treated as
        # configured (this suite tests serializer routing, not Stripe
        # credential resolution).
        patcher = patch(
            "tenant.credentials.stripe_credentials",
            return_value={
                "secret_key": "sk_test_dummy_tenant_key",
                "publishable_key": "pk_test_dummy_tenant_key",
                "live_mode": False,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = UserAccountFactory()
        self.country = CountryFactory()
        self.region = RegionFactory(country=self.country)
        # A ShippingRate is per-country now — this ad-hoc country has
        # none until this call.
        enable_rate(self.country)
        self.product = ProductFactory(
            active=True, stock=10, num_images=0, num_reviews=0
        )
        self.cart = CartFactory(user=self.user)
        CartItemFactory(cart=self.cart, product=self.product, quantity=1)
        self.create_url = reverse("order-list")

    def _create(self, data, *, expected_total=None, **headers):
        """Place the order at ``expected_total``, or else at its quote's."""
        headers.setdefault("HTTP_X_CART_ID", str(self.cart.uuid))
        if expected_total is None:
            data = quoted_body(self.client, data, **headers)
        else:
            data = {
                **data,
                "expected_total": expected_total,
                "expected_cart_digest": UNQUOTED_DIGEST,
            }
        return self.client.post(self.create_url, data, format="json", **headers)

    def _base_address(self):
        return {
            "first_name": "Alice",
            "last_name": "Smith",
            "email": "alice@example.com",
            "street": "Baker St",
            "street_number": "221B",
            "city": "Thessaloniki",
            "zipcode": "54621",
            "country_id": self.country.alpha_2,
            "region_id": self.region.alpha,
            "phone": "+306911111111",
            "shipping_kind": "home_delivery",
        }

    @patch(
        "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout"
    )
    @patch(
        "order.checkout.validation.CheckoutValidation.validate_shipping_address"
    )
    def test_online_flow_accepted_with_valid_data(
        self,
        mock_validate_address,
        mock_validate_cart,
    ):
        """Stripe (online) flow creates the order, unpaid, when all fields
        are valid: it is paid afterwards on the hosted page."""
        mock_validate_cart.return_value = {"valid": True, "errors": []}
        mock_validate_address.return_value = None

        pay_way = PayWayFactory(
            provider_code="stripe", settlement=PaySettlement.ONLINE, active=True
        )
        data = {
            **self._base_address(),
            "pay_way_id": pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
        }

        self.client.force_authenticate(user=self.user)
        response = self._create(data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], OrderStatus.PENDING.value)
        self.assertEqual(
            response.data["payment_status"], PaymentStatus.PENDING.value
        )

    @patch(
        "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout"
    )
    @patch(
        "order.checkout.validation.CheckoutValidation.validate_shipping_address"
    )
    def test_offline_flow_accepted(
        self,
        mock_validate_address,
        mock_validate_cart,
    ):
        """COD (offline) flow creates an order."""
        mock_validate_cart.return_value = {"valid": True, "errors": []}
        mock_validate_address.return_value = None

        pay_way = PayWayFactory(
            provider_code="cod",
            settlement=PaySettlement.COURIER_CASH,
            active=True,
        )
        data = {
            **self._base_address(),
            "pay_way_id": pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
        }

        self.client.force_authenticate(user=self.user)
        response = self._create(data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], OrderStatus.PENDING.value)

    @patch(
        "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout"
    )
    @patch(
        "order.checkout.validation.CheckoutValidation.validate_shipping_address"
    )
    def test_order_language_is_the_language_the_customer_shopped_in(
        self,
        mock_validate_address,
        mock_validate_cart,
    ):
        """``Order.language_code`` is seeded from the request language.

        It drives every email and the invoice for the order's lifetime
        (``get_order_language``). The storefront states the page locale
        in ``X-Language``; before the API honoured it, every order was
        seeded ``el`` whatever language the checkout was in.
        """

        mock_validate_cart.return_value = {"valid": True, "errors": []}
        mock_validate_address.return_value = None
        pay_way = PayWayFactory(
            provider_code="cod",
            settlement=PaySettlement.COURIER_CASH,
            active=True,
        )
        self.client.force_authenticate(user=self.user)

        for language in ("en", "el"):
            with self.subTest(language=language):
                cart = CartFactory(user=self.user)
                CartItemFactory(cart=cart, product=self.product, quantity=1)
                response = self._create(
                    {
                        **self._base_address(),
                        "pay_way_id": pay_way.id,
                        "terms_accepted": True,
                        "legal_documents": shown_legal_documents(language),
                    },
                    HTTP_X_CART_ID=str(cart.uuid),
                    HTTP_X_LANGUAGE=language,
                )

                self.assertEqual(response.status_code, status.HTTP_201_CREATED)
                order = Order.objects.get(pk=response.data["id"])
                self.assertEqual(order.language_code, language)

    @patch(
        "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout"
    )
    @patch(
        "order.checkout.validation.CheckoutValidation.validate_shipping_address"
    )
    def test_inactive_pay_way_rejected_at_creation(
        self, mock_validate_address, mock_validate_cart
    ):
        """An inactive pay-way is rejected at order creation (master
        switch), even though the GET pay-way list already hides it — a
        direct API call must not bypass it."""
        mock_validate_cart.return_value = {"valid": True, "errors": []}
        mock_validate_address.return_value = None

        pay_way = PayWayFactory(
            provider_code="cod",
            settlement=PaySettlement.COURIER_CASH,
            active=False,
        )
        data = {
            **self._base_address(),
            "pay_way_id": pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
        }

        self.client.force_authenticate(user=self.user)
        response = self._create(data, expected_total=UNQUOTED)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("pay_way_id", response.data)

    @patch(
        "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout"
    )
    @patch(
        "order.checkout.validation.CheckoutValidation.validate_shipping_address"
    )
    def test_unconfigured_viva_wallet_rejected_at_creation(
        self, mock_validate_address, mock_validate_cart
    ):
        """An active Viva Wallet pay-way is still rejected at order
        creation when the tenant holds no Viva credentials — tenant-only,
        no settings fallback (see src/tenant/credentials.py). The GET
        pay-way list already hides it via ``is_provider_configured``;
        this pins the same gate at the create boundary for a direct
        API call / stale client."""
        mock_validate_cart.return_value = {"valid": True, "errors": []}
        mock_validate_address.return_value = None

        pay_way = PayWayFactory(
            provider_code="viva_wallet",
            settlement=PaySettlement.ONLINE,
            active=True,
        )
        data = {
            **self._base_address(),
            "pay_way_id": pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
        }

        self.client.force_authenticate(user=self.user)
        response = self._create(data, expected_total=UNQUOTED)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("pay_way_id", response.data)

    def test_carrier_excluded_pay_way_rejected_at_creation(self):
        """A pay-way excluded for the chosen (carrier, kind) via a
        PayWayShippingExclusion row is rejected at order creation — the
        admin-configurable carrier-compatibility layer must apply at the
        create boundary, not only in the GET pay-way list. (e.g. ops
        disabling COD at a BoxNow locker for a partner without 'pay on the
        go')."""

        boxnow = ShippingProvider.objects.get(code="boxnow")
        boxnow.is_active = True
        boxnow.save(update_fields=["is_active"])

        pay_way = PayWayFactory(
            provider_code="cod",
            settlement=PaySettlement.COURIER_CASH,
            active=True,
        )
        PayWayShippingExclusionFactory(
            pay_way=pay_way,
            shipping_provider=boxnow,
            shipping_kind="pickup_point",
        )
        BoxNowLockerFactory(
            external_id="123",
            country_code=self._base_address()["country_id"],
        )

        data = {
            **self._base_address(),
            "pay_way_id": pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
            "shipping_provider_code": "boxnow",
            "shipping_kind": "pickup_point",
            "boxnow_locker_id": "123",
        }
        self.client.force_authenticate(user=self.user)
        response = self._create(data, expected_total=UNQUOTED)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("pay_way_id", response.data)

    def test_missing_pay_way_id_is_rejected(self):
        """Serializer catches missing pay_way_id before any DB lookup."""
        data = {
            **self._base_address(),
            "legal_documents": shown_legal_documents(),
            # deliberately no pay_way_id
        }

        self.client.force_authenticate(user=self.user)
        response = self._create(data, expected_total=UNQUOTED)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("pay_way_id", response.data)

    def test_create_with_optional_address_extras(self):
        """floor, location_type pass through without error."""

        pay_way = PayWayFactory(
            provider_code="cod",
            settlement=PaySettlement.COURIER_CASH,
            active=True,
        )
        data = {
            **self._base_address(),
            "pay_way_id": pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
            "floor": FloorChoicesEnum.SECOND_FLOOR,
            "location_type": LocationChoicesEnum.OFFICE,
        }

        with (
            patch(
                "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout",
                return_value={"valid": True, "errors": []},
            ),
            patch(
                "order.checkout.validation.CheckoutValidation.validate_shipping_address",
                return_value=None,
            ),
        ):
            self.client.force_authenticate(user=self.user)
            response = self._create(data)

        # 201 means the payload was accepted and routed correctly
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
