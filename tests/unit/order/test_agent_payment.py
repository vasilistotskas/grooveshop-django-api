"""Tests for agent-delegated Stripe payments (SharedPaymentToken).

Two layers:

- ``StripePaymentProvider.confirm_delegated_payment``: charges an
  agent-granted ``spt_…`` token via a server-side confirmed
  PaymentIntent (``payment_method_data[shared_payment_granted_token]``).
- ``POST /order/{id}/confirm_agent_payment?uuid=``: the flag-gated
  endpoint the agent gateway calls for ACP/UCP tokenized completion.
  ``AGENT_STRIPE_DELEGATED_ENABLED`` is off by default (pending Stripe
  Agentic Commerce enrollment) and must yield a clean 400.
"""

from __future__ import annotations

from decimal import Decimal
from unittest import mock

import stripe
from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse
from djmoney.money import Money
from rest_framework import status
from rest_framework.test import APITestCase

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import AMOUNT_MISMATCH_FLAG, Order
from order.payments.payment import StripePaymentProvider
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory

SPT = "spt_test_123"


class ConfirmDelegatedPaymentProviderTestCase(TestCase):
    def setUp(self):
        # These tests run outside any tenant context (public schema),
        # where stripe_credentials() has no fallback at all — provide a
        # stand-in tenant key so StripePaymentProvider() constructs.
        patcher = mock.patch(
            "tenant.credentials.stripe_credentials",
            return_value={
                "secret_key": "sk_test_dummy_tenant_key",
                "publishable_key": "pk_test_dummy_tenant_key",
                "live_mode": False,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @mock.patch("order.payments.payment.stripe.PaymentIntent.create")
    def test_charges_token_with_confirmed_payment_intent(
        self, mock_create
    ) -> None:
        mock_pi = mock.Mock()
        mock_pi.id = "pi_agent_123"
        mock_pi.status = "succeeded"
        mock_create.return_value = mock_pi

        with mock.patch(
            "order.payments.payment.PaymentIntent.sync_from_stripe_data"
        ):
            provider = StripePaymentProvider()
            success, data = provider.confirm_delegated_payment(
                amount=Money(
                    amount=Decimal("47.50"),
                    currency=settings.DEFAULT_CURRENCY,
                ),
                order_id="42",
                order_uuid="0e35c7e5-8a5d-4f6e-9be1-2be929e14a41",
                token=SPT,
            )

        self.assertTrue(success)
        self.assertEqual(data["payment_id"], "pi_agent_123")
        self.assertEqual(data["status"], PaymentStatus.COMPLETED)

        kwargs = mock_create.call_args.kwargs
        self.assertEqual(kwargs["amount"], 4750)
        self.assertTrue(kwargs["confirm"])
        self.assertEqual(
            kwargs["payment_method_data"],
            {"shared_payment_granted_token": SPT},
        )
        self.assertEqual(
            kwargs["idempotency_key"],
            "agent_spt_0e35c7e5-8a5d-4f6e-9be1-2be929e14a41",
        )

    @mock.patch("order.payments.payment.stripe.PaymentIntent.create")
    def test_stripe_error_returns_failure(self, mock_create) -> None:
        mock_create.side_effect = stripe.StripeError("token expired")
        provider = StripePaymentProvider()
        success, data = provider.confirm_delegated_payment(
            amount=Money(
                amount=Decimal("10.00"), currency=settings.DEFAULT_CURRENCY
            ),
            order_id="42",
            order_uuid="0e35c7e5-8a5d-4f6e-9be1-2be929e14a41",
            token=SPT,
        )
        self.assertFalse(success)
        self.assertIn("error", data)


class ConfirmAgentPaymentEndpointTestCase(APITestCase):
    def setUp(self):
        # These tests run outside any tenant context (public schema),
        # where stripe_credentials() has no fallback at all —
        # PayWayService.is_provider_configured("stripe") needs a
        # stand-in tenant key so the endpoint doesn't 400 before
        # reaching the behaviour under test.
        patcher = mock.patch(
            "tenant.credentials.stripe_credentials",
            return_value={
                "secret_key": "sk_test_dummy_tenant_key",
                "publishable_key": "pk_test_dummy_tenant_key",
                "live_mode": False,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _guest_stripe_order(self) -> Order:
        pay_way = PayWayFactory.create_online_payment(provider_code="stripe")
        order = OrderFactory(
            user=None,
            pay_way=pay_way,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            amount_due=Money(
                amount=Decimal("0.00"), currency=settings.DEFAULT_CURRENCY
            ),
        )
        return Order.objects.get(pk=order.pk)

    def _url(self, order: Order) -> str:
        return (
            reverse("order-confirm-agent-payment", kwargs={"pk": order.pk})
            + f"?uuid={order.uuid}"
        )

    def test_disabled_flag_returns_clean_400(self) -> None:
        # AGENT_STRIPE_DELEGATED_ENABLED defaults to False.
        order = self._guest_stripe_order()
        response = self.client.post(
            self._url(order),
            {"sharedPaymentToken": SPT},
            format="json",
            HTTP_ACCEPT_LANGUAGE="en",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not enabled", response.json()["detail"])

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    @mock.patch("order.views.order.get_payment_provider")
    def test_successful_charge_marks_order_paid(self, mock_get) -> None:
        order = self._guest_stripe_order()
        mock_get.return_value.confirm_delegated_payment.return_value = (
            True,
            {
                "payment_id": "pi_agent_123",
                "status": PaymentStatus.COMPLETED,
                "amount": str(order.calculate_order_total_amount().amount),
                "currency": str(settings.DEFAULT_CURRENCY),
                "provider": "stripe",
            },
        )
        response = self.client.post(
            self._url(order), {"sharedPaymentToken": SPT}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # response.data holds pre-render (snake_case) keys; the camelCase
        # conversion happens in the renderer.
        self.assertEqual(response.data["payment_id"], "pi_agent_123")
        self.assertEqual(response.data["status"], PaymentStatus.COMPLETED)

        row = (
            Order.objects.filter(pk=order.pk)
            .values("payment_status", "payment_id", "payment_method")
            .first()
        )
        self.assertEqual(row["payment_status"], PaymentStatus.COMPLETED)
        self.assertEqual(row["payment_id"], "pi_agent_123")
        self.assertEqual(row["payment_method"], "stripe_agent_spt")

        token_kwarg = (
            mock_get.return_value.confirm_delegated_payment.call_args.kwargs
        )
        self.assertEqual(token_kwarg["token"], SPT)
        self.assertEqual(token_kwarg["order_uuid"], str(order.uuid))

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    @mock.patch("order.views.order.get_payment_provider")
    def test_a_charge_advances_and_ships_the_order_once_with_its_webhook(
        self, mock_get
    ) -> None:
        """The delegated charge is a payment-succeeded path like the others:
        the order is PROCESSING, booked and shipped now, and the
        ``payment_intent.succeeded`` that follows finds it settled."""
        from order.enum.payment_transaction import PaymentTransactionKind
        from order.payments.service import PaymentSettlementService

        order = self._guest_stripe_order()
        owed = order.calculate_order_total_amount()
        mock_get.return_value.confirm_delegated_payment.return_value = (
            True,
            {
                "payment_id": "pi_agent_once",
                "status": PaymentStatus.COMPLETED,
                "amount": str(owed.amount),
                "currency": str(owed.currency),
                "provider": "stripe",
            },
        )

        with mock.patch(
            "shipping.services.ShippingService.dispatch_create_shipment_task"
        ) as dispatch:
            response = self.client.post(
                self._url(order), {"sharedPaymentToken": SPT}, format="json"
            )
            PaymentSettlementService.handle_payment_succeeded(
                "pi_agent_once", captured=owed
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.PROCESSING)
        self.assertEqual(order.payment_status, PaymentStatus.COMPLETED)
        self.assertEqual(order.payment_method, "stripe_agent_spt")
        self.assertIsNotNone(order.confirmed_at)
        dispatch.assert_called_once()
        self.assertEqual(
            order.payment_transactions.filter(
                kind=PaymentTransactionKind.CHARGE
            ).count(),
            1,
        )

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    @mock.patch("order.views.order.get_payment_provider")
    def test_successful_charge_clears_orders_cart_lines_once(
        self, mock_get
    ) -> None:
        from cart.models import Cart, CartItem
        from order.models.item import OrderItem
        from order.payments.service import PaymentSettlementService
        from product.factories.product import ProductFactory

        product = ProductFactory(num_images=0, num_reviews=0)
        cart = Cart.objects.create(user=None)
        CartItem.objects.create(cart=cart, product=product, quantity=2)
        order = self._guest_stripe_order()
        order.items.all().delete()
        order.metadata = {"cart_snapshot": {"cart_uuid": str(cart.uuid)}}
        order.save(update_fields=["metadata"])
        OrderItem.objects.create(
            order=order,
            product=product,
            quantity=1,
            price=Money(Decimal("10.00"), settings.DEFAULT_CURRENCY),
            sort_order=1,
        )
        total = order.calculate_order_total_amount()
        mock_get.return_value.confirm_delegated_payment.return_value = (
            True,
            {
                "payment_id": "pi_agent_clear_1",
                "status": PaymentStatus.COMPLETED,
                "amount": str(total.amount),
                "currency": str(total.currency),
                "provider": "stripe",
            },
        )

        response = self.client.post(
            self._url(order), {"sharedPaymentToken": SPT}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(cart.items.get(product=product).quantity, 1)

        # Follow-up payment_intent.succeeded webhook must not remove the
        # remaining unit.
        PaymentSettlementService.handle_payment_succeeded(
            "pi_agent_clear_1", captured=total
        )
        self.assertEqual(cart.items.get(product=product).quantity, 1)

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    @mock.patch("order.views.order.get_payment_provider")
    def test_a_charge_on_an_order_canceled_meanwhile_is_booked_not_confirmed(
        self, mock_get
    ) -> None:
        """The order is canceled while the token is charged: the money is
        booked as a payment after the cancel (staff are paged) and the
        order is neither revived nor announced."""
        order = self._guest_stripe_order()

        def _charge_while_canceled(**_kwargs):
            Order.objects.filter(pk=order.pk).update(
                status=OrderStatus.CANCELED,
                payment_status=PaymentStatus.CANCELED,
                confirmed_at=None,
            )
            return (
                True,
                {
                    "payment_id": "pi_agent_late",
                    "status": PaymentStatus.COMPLETED,
                    "amount": "47.50",
                    "currency": str(settings.DEFAULT_CURRENCY),
                    "provider": "stripe",
                },
            )

        mock_get.return_value.confirm_delegated_payment.side_effect = (
            _charge_while_canceled
        )
        with mock.patch("emails.send.send_email"):
            response = self.client.post(
                self._url(order), {"sharedPaymentToken": SPT}, format="json"
            )

        # The agent is not told the canceled order is paid.
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], PaymentStatus.PENDING)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.CANCELED)
        self.assertIsNone(order.confirmed_at)
        self.assertEqual(
            order.metadata["payment_after_cancel"]["payment_id"],
            "pi_agent_late",
        )

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    @mock.patch("order.views.order.get_payment_provider")
    def test_a_charge_of_another_amount_is_flagged_and_not_reported_paid(
        self, mock_get
    ) -> None:
        """The order's total moved after the amount was read: the charge is
        booked and flagged for staff, the order is not paid or confirmed,
        and the agent is not told it is."""
        order = self._guest_stripe_order()
        short = order.calculate_order_total_amount().amount - Decimal(1)
        mock_get.return_value.confirm_delegated_payment.return_value = (
            True,
            {
                "payment_id": "pi_agent_short",
                "status": PaymentStatus.COMPLETED,
                "amount": str(short),
                "currency": str(settings.DEFAULT_CURRENCY),
                "provider": "stripe",
            },
        )
        with mock.patch("emails.send.send_email"):
            response = self.client.post(
                self._url(order), {"sharedPaymentToken": SPT}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], PaymentStatus.PENDING)
        self.assertEqual(response.data["payment_id"], "pi_agent_short")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, PaymentStatus.PENDING)
        self.assertIsNone(order.confirmed_at)
        self.assertEqual(
            order.metadata[AMOUNT_MISMATCH_FLAG]["transaction_id"],
            "pi_agent_short",
        )

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    @mock.patch("order.views.order.get_payment_provider")
    def test_unsettled_charge_records_the_intent_without_paying(
        self, mock_get
    ) -> None:
        """A charge Stripe has not settled yet (e.g. ``processing``)
        keeps the intent id on the order for the webhook to settle, but
        must not mark the order paid."""
        order = self._guest_stripe_order()
        mock_get.return_value.confirm_delegated_payment.return_value = (
            True,
            {
                "payment_id": "pi_agent_pending",
                "status": PaymentStatus.PROCESSING,
                "amount": "47.50",
                "currency": str(settings.DEFAULT_CURRENCY),
                "provider": "stripe",
            },
        )
        response = self.client.post(
            self._url(order), {"sharedPaymentToken": SPT}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["payment_id"], "pi_agent_pending")
        row = (
            Order.objects.filter(pk=order.pk)
            .values("payment_status", "payment_id", "amount_due")
            .first()
        )
        self.assertEqual(row["payment_status"], PaymentStatus.PENDING)
        self.assertEqual(row["payment_id"], "pi_agent_pending")
        self.assertEqual(row["amount_due"], Decimal("0.00"))

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    def test_non_stripe_pay_way_rejected(self) -> None:
        pay_way = PayWayFactory.create_offline_payment(
            provider_code="cash_on_delivery",
            settlement=PaySettlement.COURIER_CASH,
        )
        order = OrderFactory(
            user=None,
            pay_way=pay_way,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        response = self.client.post(
            self._url(order), {"sharedPaymentToken": SPT}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Message is localized (real i18n returns Greek) — the provider
        # name survives translation.
        self.assertIn("Stripe", response.data["detail"])

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    def test_already_paid_rejected(self) -> None:
        order = self._guest_stripe_order()
        order.mark_as_paid(payment_id="pi_prior")
        response = self.client.post(
            self._url(order), {"sharedPaymentToken": SPT}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Localized message — assert the rejection shape, and that the
        # prior payment id was not overwritten.
        self.assertIn("detail", response.data)
        row = Order.objects.filter(pk=order.pk).values("payment_id").first()
        self.assertEqual(row["payment_id"], "pi_prior")

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    @mock.patch("order.views.order.get_payment_provider")
    def test_provider_failure_leaves_order_unpaid(self, mock_get) -> None:
        order = self._guest_stripe_order()
        mock_get.return_value.confirm_delegated_payment.return_value = (
            False,
            {"error": "token expired", "stripe_error": True},
        )
        response = self.client.post(
            self._url(order), {"sharedPaymentToken": SPT}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        row = Order.objects.filter(pk=order.pk).values("payment_status").first()
        self.assertEqual(row["payment_status"], PaymentStatus.PENDING)

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    def test_guest_without_uuid_is_denied(self) -> None:
        order = self._guest_stripe_order()
        url = reverse("order-confirm-agent-payment", kwargs={"pk": order.pk})
        response = self.client.post(
            url, {"sharedPaymentToken": SPT}, format="json"
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    @override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
    def test_missing_token_is_a_validation_error(self) -> None:
        order = self._guest_stripe_order()
        response = self.client.post(self._url(order), {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
