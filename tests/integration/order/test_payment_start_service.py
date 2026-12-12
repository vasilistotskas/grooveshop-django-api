"""``PaymentStartService``: when a payment may start for an order, and how a
hosted checkout opens (#578).

The view of ``create_checkout_session`` only validates the body and maps
what the service raises to a response; ``test_payment_start_requires_open_order.py``
and ``test_one_payable_link.py`` pin those responses, these tests pin the
rules and the locking behind them.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from order.enum.payment_start import PaymentRefusal
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import (
    CheckoutSessionFailedError,
    OrderChangedDuringPaymentError,
    OrderNotPayableError,
    PaymentMethodNotOnlineError,
    PaymentWindowExpiredError,
    PayWayUnavailableError,
)
from order.factories.order import OrderFactory
from order.models.order import Order
from order.payments.provider import LiveCheckoutSession
from order.payments.start import HostedCheckout, PaymentStartService
from pay_way.factories import PayWayFactory
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

SESSION = {
    "success_url": "https://shop.example/ok",
    "cancel_url": "https://shop.example/no",
    "customer_email": "buyer@example.com",
    "description": "Payment for Order",
    "subscriber_id": None,
}


def _order(**kwargs):
    kwargs.setdefault("status", OrderStatus.PENDING)
    kwargs.setdefault("payment_status", PaymentStatus.PENDING)
    kwargs.setdefault("pay_way", PayWayFactory.create_online_payment())
    kwargs.setdefault("payment_id", "")
    return OrderFactory(
        user=UserAccountFactory(num_addresses=0),
        num_order_items=0,
        **kwargs,
    )


def _past_window(order):
    Order.objects.filter(pk=order.pk).update(
        created_at=timezone.now() - timedelta(days=30)
    )
    order.refresh_from_db()
    return order


def _provider() -> Mock:
    """A provider with no payment recorded on the order and none live."""
    provider = Mock(min_hosted_session=timedelta(0), code="stripe")
    provider.supports_payment_intent = False
    provider.recorded_checkout_session.side_effect = lambda metadata: (
        metadata.get("session")
    )
    provider.record_checkout_session.side_effect = lambda metadata, session_id: (
        metadata.update({"session": session_id})
    )
    provider.live_checkout_session.return_value = None
    provider.checkout_session_params.return_value = {}
    return provider


def _opened(session_id: str = "cs_new", expires=None) -> tuple[bool, dict]:
    return True, {
        "session_id": session_id,
        "checkout_url": f"https://checkout.example/{session_id}",
        "status": "created",
        "amount": "10.00",
        "currency": "EUR",
        "provider": "stripe",
        "expires_at": expires or timezone.now() + timedelta(minutes=31),
    }


def _live(session_id: str) -> LiveCheckoutSession:
    return LiveCheckoutSession(
        session_id=session_id,
        checkout_url=f"https://checkout.example/{session_id}",
        expires_at=timezone.now() + timedelta(minutes=20),
    )


class TestRefusal:
    def test_payment_start_service_refusal_already_paid(self):
        order = _past_window(_order(payment_status=PaymentStatus.COMPLETED))

        # Past its window too: "already paid" wins.
        assert PaymentStartService.refusal(order) == PaymentRefusal.ALREADY_PAID

    def test_payment_start_service_refusal_not_open_for_canceled(self):
        order = _order(
            status=OrderStatus.CANCELED, payment_status=PaymentStatus.CANCELED
        )

        assert PaymentStartService.refusal(order) == PaymentRefusal.NOT_OPEN

    def test_payment_start_service_refusal_window_expired(self):
        order = _past_window(_order())

        assert (
            PaymentStartService.refusal(order) == PaymentRefusal.WINDOW_EXPIRED
        )

    def test_payment_start_service_refusal_none_for_pending_unpaid_in_window(
        self,
    ):
        assert PaymentStartService.refusal(_order()) is None


class TestHostedCheckoutProvider:
    def test_payment_start_service_hosted_checkout_provider_refuses_a_refused_order(
        self,
    ):
        """The refusal comes before the pay way is looked at."""
        order = _order(
            pay_way=PayWayFactory.create_offline_payment(),
            payment_status=PaymentStatus.COMPLETED,
        )

        with pytest.raises(OrderNotPayableError) as caught:
            PaymentStartService.hosted_checkout_provider(order)

        assert caught.value.refusal == PaymentRefusal.ALREADY_PAID

    def test_payment_start_service_hosted_checkout_provider_refuses_non_hosted_pay_way(
        self,
    ):
        order = _order(pay_way=PayWayFactory.create_offline_payment())

        with pytest.raises(PaymentMethodNotOnlineError):
            PaymentStartService.hosted_checkout_provider(order)

    def test_payment_start_service_hosted_checkout_provider_refuses_unconfigured_provider(
        self,
    ):
        order = _order()

        with (
            patch(
                "pay_way.services.PayWayService.is_provider_configured",
                return_value=False,
            ),
            pytest.raises(PayWayUnavailableError) as caught,
        ):
            PaymentStartService.hosted_checkout_provider(order)

        assert caught.value.pay_way_id == order.pay_way_id

    def test_payment_start_service_hosted_checkout_provider_returns_the_provider(
        self,
    ):
        order = _order()
        provider = _provider()

        with (
            patch(
                "pay_way.services.PayWayService.is_provider_configured",
                return_value=True,
            ),
            patch(
                "order.payments.start.get_payment_provider",
                return_value=provider,
            ) as get_provider,
        ):
            assert (
                PaymentStartService.hosted_checkout_provider(order) is provider
            )

        get_provider.assert_called_once_with(order.pay_way.provider_code)


class TestOpenHostedCheckout:
    def test_payment_start_service_open_hosted_checkout_reuses_live_session(
        self,
    ):
        order = _order()
        provider = _provider()
        provider.live_checkout_session.return_value = _live("cs_live")

        opened = PaymentStartService.open_hosted_checkout(
            order, provider, **SESSION
        )

        assert opened == HostedCheckout(
            session_id="cs_live",
            checkout_url="https://checkout.example/cs_live",
            status="open",
            amount=order.calculate_order_total_amount(),
            provider="stripe",
            expires_at=provider.live_checkout_session.return_value.expires_at,
        )
        provider.create_checkout_session.assert_not_called()

    def test_payment_start_service_open_hosted_checkout_refuses_when_min_session_does_not_fit(
        self,
    ):
        order = _order(payment_id="pi_1")
        provider = _provider()
        provider.supports_payment_intent = True
        provider.min_hosted_session = timedelta(days=30)

        with pytest.raises(PaymentWindowExpiredError):
            PaymentStartService.open_hosted_checkout(order, provider, **SESSION)

        # A refused request closes no intent and opens no link.
        provider.close_payment.assert_not_called()
        provider.create_checkout_session.assert_not_called()

    def test_payment_start_service_open_hosted_checkout_closes_open_intent_before_minting(
        self,
    ):
        order = _order(payment_id="pi_1")
        provider = _provider()
        provider.supports_payment_intent = True
        calls: list[str] = []
        provider.close_payment.side_effect = lambda _order: (
            calls.append("close") or True
        )
        provider.create_checkout_session.side_effect = lambda **_kwargs: (
            calls.append("create") or _opened()
        )

        PaymentStartService.open_hosted_checkout(order, provider, **SESSION)

        assert calls == ["close", "create"]

    def test_payment_start_service_open_hosted_checkout_passes_what_the_provider_needs(
        self,
    ):
        order = _order()
        provider = _provider()
        provider.checkout_session_params.return_value = {"shipping_price": 3}
        provider.create_checkout_session.return_value = _opened()

        PaymentStartService.open_hosted_checkout(
            order, provider, **{**SESSION, "subscriber_id": 7}
        )

        provider.create_checkout_session.assert_called_once()
        kwargs = provider.create_checkout_session.call_args.kwargs
        assert kwargs["order_id"] == str(order.id)
        assert kwargs["subject"] == str(order.uuid)
        assert kwargs["amount"] == order.calculate_order_total_amount()
        assert kwargs["success_url"] == SESSION["success_url"]
        assert kwargs["customer_email"] == SESSION["customer_email"]
        assert kwargs["shipping_price"] == 3
        assert kwargs["subscriber_id"] == 7

    def test_payment_start_service_open_hosted_checkout_records_session_and_hold_under_lock(
        self,
    ):
        order = _order()
        provider = _provider()
        expires = timezone.now() + timedelta(minutes=31)
        called_after: list[int] = []

        def mint(**_kwargs):
            called_after.append(len(context))
            return _opened("cs_new", expires)

        provider.create_checkout_session.side_effect = mint

        with CaptureQueriesContext(connection) as context:
            opened = PaymentStartService.open_hosted_checkout(
                order, provider, **SESSION
            )

        assert opened.session_id == "cs_new"
        assert opened.status == "created"
        assert opened.expires_at == expires
        locks = [
            index
            for index, query in enumerate(context.captured_queries)
            if "FOR UPDATE" in query["sql"]
        ]
        assert len(locks) == 1
        assert "order_order" in context.captured_queries[locks[0]]["sql"]
        # Nothing is locked while the provider is called.
        assert locks[0] >= called_after[0]
        order.refresh_from_db()
        assert order.metadata["session"] == "cs_new"
        assert order.payment_hold_expires_at == expires

    def test_payment_start_service_open_hosted_checkout_concurrent_loser_discards_and_returns_recorded(
        self,
    ):
        order = _order()
        provider = _provider()
        provider.live_checkout_session.side_effect = [None, _live("cs_other")]

        def another_request_records_first(**_kwargs):
            Order.objects.filter(pk=order.pk).update(
                metadata={"session": "cs_other"}
            )
            return _opened("cs_new")

        provider.create_checkout_session.side_effect = (
            another_request_records_first
        )

        opened = PaymentStartService.open_hosted_checkout(
            order, provider, **SESSION
        )

        assert opened.session_id == "cs_other"
        assert opened.status == "open"
        provider.discard_checkout_session.assert_called_once_with("cs_new")
        provider.record_checkout_session.assert_not_called()

    def test_payment_start_service_open_hosted_checkout_raises_order_changed_when_canceled_meanwhile(
        self,
    ):
        order = _order()
        provider = _provider()

        def cancel_then_open(**_kwargs):
            Order.objects.filter(pk=order.pk).update(
                status=OrderStatus.CANCELED,
                payment_status=PaymentStatus.CANCELED,
            )
            return _opened("cs_new")

        provider.create_checkout_session.side_effect = cancel_then_open

        with pytest.raises(OrderChangedDuringPaymentError):
            PaymentStartService.open_hosted_checkout(order, provider, **SESSION)

        provider.discard_checkout_session.assert_called_once_with("cs_new")
        provider.record_checkout_session.assert_not_called()
        order.refresh_from_db()
        assert order.payment_hold_expires_at is None

    def test_payment_start_service_open_hosted_checkout_raises_failed_with_provider_error(
        self,
    ):
        order = _order()
        provider = _provider()
        provider.create_checkout_session.return_value = (
            False,
            {"error": "card_declined"},
        )

        with pytest.raises(CheckoutSessionFailedError) as caught:
            PaymentStartService.open_hosted_checkout(order, provider, **SESSION)

        assert caught.value.provider_error == {"error": "card_declined"}
        provider.record_checkout_session.assert_not_called()
