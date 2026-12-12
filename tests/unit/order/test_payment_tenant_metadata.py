"""Tests that StripePaymentProvider tags every Stripe call with the
current tenant's schema so revenue can be attributed per tenant when
multiple tenants share one platform Stripe account.

``Tenant.stripe_connect_account_id`` is also echoed into the metadata
when present — the hook is the groundwork for future Stripe Connect
support where charges are routed to the tenant's own account.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import pytest
from django.conf import settings
from djmoney.money import Money

from order.payments.payment_binding import PaymentPurpose
from order.payments.stripe_provider import StripePaymentProvider


@pytest.fixture
def amount():
    return Money(amount=Decimal("100.00"), currency=settings.DEFAULT_CURRENCY)


def _fake_tenant(schema_name: str = "webside", connect_id: str | None = None):
    return SimpleNamespace(
        schema_name=schema_name,
        stripe_connect_account_id=connect_id or "",
        # Providers now construct against the tenant's OWN Stripe
        # identity — a keyless tenant raises ImproperlyConfigured. No
        # platform-account fallback exists anymore.
        stripe_secret_key="sk_test_fake_tenant_key",
    )


def _stub_stripe_payment_intent():
    pi = mock.Mock()
    pi.id = "pi_test"
    pi.status = "succeeded"
    pi.client_secret = "secret"
    pi.next_action = None
    return pi


class TestProcessPaymentMetadata:
    @mock.patch(
        "order.payments.stripe_provider.PaymentIntent.sync_from_stripe_data"
    )
    @mock.patch("order.payments.stripe_provider.stripe.PaymentIntent.create")
    def test_includes_tenant_schema_in_metadata(
        self, mock_create, _mock_sync, amount, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(_fake_tenant(schema_name="webside"))
        mock_create.return_value = _stub_stripe_payment_intent()

        provider = StripePaymentProvider()
        provider.process_payment(
            amount,
            order_id="order-1",
            order_uuid="giftcard_purchase-uuid",
            customer_email="",
            purpose=PaymentPurpose.GIFT_CARD,
            subject="purchase-uuid",
        )

        mock_create.assert_called_once()
        metadata = mock_create.call_args.kwargs["metadata"]
        assert metadata["tenant_schema"] == "webside"
        assert metadata["order_id"] == "order-1"

    @mock.patch(
        "order.payments.stripe_provider.PaymentIntent.sync_from_stripe_data"
    )
    @mock.patch("order.payments.stripe_provider.stripe.PaymentIntent.create")
    def test_includes_stripe_connect_id_when_present(
        self, mock_create, _mock_sync, amount, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(
            _fake_tenant(schema_name="tenant-b", connect_id="acct_123")
        )
        mock_create.return_value = _stub_stripe_payment_intent()

        provider = StripePaymentProvider()
        provider.process_payment(
            amount,
            order_id="order-2",
            order_uuid="giftcard_purchase-uuid",
            customer_email="",
            purpose=PaymentPurpose.GIFT_CARD,
            subject="purchase-uuid",
        )

        metadata = mock_create.call_args.kwargs["metadata"]
        assert metadata["tenant_stripe_account"] == "acct_123"

    @mock.patch(
        "order.payments.stripe_provider.PaymentIntent.sync_from_stripe_data"
    )
    @mock.patch("order.payments.stripe_provider.stripe.PaymentIntent.create")
    def test_omits_stripe_connect_id_when_blank(
        self, mock_create, _mock_sync, amount, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(
            _fake_tenant(schema_name="webside", connect_id="")
        )
        mock_create.return_value = _stub_stripe_payment_intent()

        provider = StripePaymentProvider()
        provider.process_payment(
            amount,
            order_id="order-3",
            order_uuid="giftcard_purchase-uuid",
            customer_email="",
            purpose=PaymentPurpose.GIFT_CARD,
            subject="purchase-uuid",
        )

        metadata = mock_create.call_args.kwargs["metadata"]
        assert "tenant_stripe_account" not in metadata

    @mock.patch(
        "order.payments.stripe_provider.PaymentIntent.sync_from_stripe_data"
    )
    @mock.patch("order.payments.stripe_provider.stripe.PaymentIntent.create")
    @mock.patch("tenant.credentials.stripe_credentials")
    def test_defaults_to_public_when_no_tenant(
        self,
        mock_creds,
        mock_create,
        _mock_sync,
        amount,
        bind_tenant_and_schema,
    ):
        # When Celery / tests run outside a tenant request the schema
        # falls back to "public" so finance still has a value to key on.
        # stripe_credentials() has no fallback for the no-tenant case —
        # mock it so the provider still constructs; the test is about
        # the tenant_schema metadata value, not credential resolution.
        mock_creds.return_value = {
            "secret_key": "sk_test_dummy_tenant_key",
            "publishable_key": "pk_test_dummy_tenant_key",
            "live_mode": False,
        }
        bind_tenant_and_schema(None)
        mock_create.return_value = _stub_stripe_payment_intent()

        provider = StripePaymentProvider()
        provider.process_payment(
            amount,
            order_id="order-4",
            order_uuid="giftcard_purchase-uuid",
            customer_email="",
            purpose=PaymentPurpose.GIFT_CARD,
            subject="purchase-uuid",
        )

        metadata = mock_create.call_args.kwargs["metadata"]
        assert metadata["tenant_schema"] == "public"


class TestRefundMetadata:
    @mock.patch("order.payments.stripe_provider.Refund.sync_from_stripe_data")
    @mock.patch("order.payments.stripe_provider.stripe.Refund.create")
    def test_includes_tenant_schema(
        self, mock_refund, _mock_sync, amount, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(_fake_tenant(schema_name="tenant-c"))
        mock_refund.return_value = mock.Mock(
            id="re_1", status="succeeded", amount=10000, currency="eur"
        )

        provider = StripePaymentProvider()
        provider.refund_payment(
            "pi_some", amount, idempotency_key="order-1-refund-1"
        )

        refund_kwargs = mock_refund.call_args.kwargs
        assert refund_kwargs["metadata"]["tenant_schema"] == "tenant-c"


class TestCheckoutSessionMetadata:
    @mock.patch("order.payments.stripe_provider.stripe.checkout.Session.create")
    def test_session_and_payment_intent_both_tagged(
        self, mock_session, amount, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(_fake_tenant(schema_name="webside"))
        mock_session.return_value = mock.Mock(
            id="cs_1", url="https://stripe/cs_1", expires_at=1_800_000_000
        )

        provider = StripePaymentProvider()
        ok, _data = provider.create_checkout_session(
            amount=amount,
            order_id="order-5",
            success_url="https://webside.gr/ok",
            cancel_url="https://webside.gr/cancel",
            purpose=PaymentPurpose.ORDER,
            subject="order-uuid",
        )

        assert ok
        kwargs = mock_session.call_args.kwargs
        assert kwargs["metadata"]["tenant_schema"] == "webside"
        assert (
            kwargs["payment_intent_data"]["metadata"]["tenant_schema"]
            == "webside"
        )
