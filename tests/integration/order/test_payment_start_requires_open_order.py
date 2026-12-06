"""A payment may only be started on an order that is still waiting for one.

Cancelling an unpaid order releases its stock and settles its payment
to CANCELED (``Order.settle_unpaid_payment``). Opening a hosted checkout
session for it anyway, or charging an agent's delegated card, takes money
for goods that will never ship — ``record_payment_after_cancel`` then
books the charge and alerts ops for a manual refund. Every endpoint that
starts a payment refuses such an order before the provider is ever
called, and one cancelled while the provider call is in flight is not
reopened.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import (
    PaymentInProgressError,
    PaymentStatusUnavailableError,
)
from order.factories.order import OrderFactory
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from pay_way.factories import PayWayFactory
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

REFUSAL = "This order is no longer open for payment."


@pytest.fixture
def canceled_order():
    user = UserAccountFactory(num_addresses=0)
    order = OrderFactory(
        user=user,
        num_order_items=0,
        pay_way=PayWayFactory.create_online_payment(),
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        payment_id="pi_before_cancel",
    )
    OrderLifecycleService.cancel_order(order, refund_payment=False)
    order.refresh_from_db()
    assert order.status == OrderStatus.CANCELED
    return order


@pytest.mark.parametrize(
    "route",
    [
        "order-create-checkout-session",
        "order-confirm-agent-payment",
    ],
)
@override_settings(AGENT_STRIPE_DELEGATED_ENABLED=True)
def test_a_canceled_order_cannot_start_a_payment(canceled_order, route):
    client = APIClient(HTTP_ACCEPT_LANGUAGE="en")
    client.force_authenticate(user=canceled_order.user)

    # The store is fully configured, so the order is the only reason
    # left to refuse; the provider itself must never be reached.
    with (
        patch(
            "pay_way.services.PayWayService.is_provider_configured",
            return_value=True,
        ),
        patch("order.views.order.get_payment_provider") as agent_provider,
        patch("order.payments.start.get_payment_provider") as start_provider,
    ):
        response = client.post(
            reverse(route, kwargs={"pk": canceled_order.pk}), {}, format="json"
        )

    assert response.status_code == 400, response.data
    assert response.json()["detail"] == REFUSAL
    agent_provider.assert_not_called()
    start_provider.assert_not_called()
    canceled_order.refresh_from_db()
    assert canceled_order.payment_status == PaymentStatus.CANCELED
    assert canceled_order.payment_id == "pi_before_cancel"


def test_a_cancel_during_the_provider_call_is_not_overwritten():
    """The provider call runs without the row lock. A cancel landing
    meanwhile wins: the session just opened is ended, never recorded and
    its link never handed out."""
    user = UserAccountFactory(num_addresses=0)
    order = OrderFactory(
        user=user,
        num_order_items=0,
        pay_way=PayWayFactory.create_online_payment(),
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        payment_id="",
    )
    provider = Mock(min_hosted_session=timedelta(0))
    provider.recorded_checkout_session.return_value = None
    provider.live_checkout_session.return_value = None
    provider.checkout_session_params.return_value = {}

    def cancel_then_open(**kwargs):
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.CANCELED,
        )
        return True, {
            "session_id": "cs_opened_meanwhile",
            "checkout_url": "https://checkout.example/cs_opened_meanwhile",
        }

    provider.create_checkout_session.side_effect = cancel_then_open
    client = APIClient(HTTP_ACCEPT_LANGUAGE="en")
    client.force_authenticate(user=user)

    with (
        patch(
            "pay_way.services.PayWayService.is_provider_configured",
            return_value=True,
        ),
        patch(
            "order.payments.start.get_payment_provider",
            return_value=provider,
        ),
    ):
        response = client.post(
            reverse("order-create-checkout-session", kwargs={"pk": order.pk}),
            {
                "successUrl": "https://shop.example/ok",
                "cancelUrl": "https://shop.example/no",
            },
            format="json",
        )

    assert response.status_code == 409, response.data
    assert response.json() == {
        "detail": (
            "This order changed while the payment was being prepared. "
            "Reload it and try again."
        ),
        "code": "order_changed_during_payment",
    }
    assert "cs_opened_meanwhile" not in str(response.data)
    provider.discard_checkout_session.assert_called_once_with(
        "cs_opened_meanwhile"
    )
    order.refresh_from_db()
    assert order.status == OrderStatus.CANCELED
    assert order.payment_status == PaymentStatus.CANCELED
    assert order.payment_id == ""
    provider.record_checkout_session.assert_not_called()


# What the client reads from every refusal of ``create_checkout_session``:
# the gateway branches on ``code``, a person reads ``detail``, a retrying
# client reads ``Retry-After``. Each test pins the whole body.

SESSION_BODY = {
    "successUrl": "https://shop.example/ok",
    "cancelUrl": "https://shop.example/no",
}


def _pending_order(user=None, **kwargs):
    user = user or UserAccountFactory(num_addresses=0)
    kwargs.setdefault("pay_way", PayWayFactory.create_online_payment())
    kwargs.setdefault("payment_status", PaymentStatus.PENDING)
    return OrderFactory(
        user=user,
        num_order_items=0,
        status=OrderStatus.PENDING,
        payment_id="",
        **kwargs,
    )


def _provider():
    provider = Mock(min_hosted_session=timedelta(0))
    provider.recorded_checkout_session.return_value = None
    provider.live_checkout_session.return_value = None
    provider.checkout_session_params.return_value = {}
    return provider


def _ask_for_a_session(order, provider=None, *, configured=True):
    client = APIClient(HTTP_ACCEPT_LANGUAGE="en")
    client.force_authenticate(user=order.user)
    with (
        patch(
            "pay_way.services.PayWayService.is_provider_configured",
            return_value=configured,
        ),
        patch(
            "order.payments.start.get_payment_provider",
            return_value=provider or _provider(),
        ),
    ):
        return client.post(
            reverse("order-create-checkout-session", kwargs={"pk": order.pk}),
            SESSION_BODY,
            format="json",
        )


def test_a_paid_order_is_refused_with_order_not_payable():
    order = _pending_order(payment_status=PaymentStatus.COMPLETED)

    response = _ask_for_a_session(order)

    assert response.status_code == 400, response.data
    assert response.json() == {
        "detail": "This order has already been paid.",
        "code": "order_not_payable",
    }


def test_a_paid_order_past_its_window_is_still_already_paid():
    order = _pending_order(payment_status=PaymentStatus.COMPLETED)
    Order.objects.filter(pk=order.pk).update(
        created_at=timezone.now() - timedelta(days=30)
    )
    order.refresh_from_db()

    response = _ask_for_a_session(order)

    assert response.status_code == 400, response.data
    assert response.json()["code"] == "order_not_payable"


def test_a_canceled_order_is_refused_with_order_not_payable(canceled_order):
    response = _ask_for_a_session(canceled_order)

    assert response.status_code == 400, response.data
    assert response.json() == {"detail": REFUSAL, "code": "order_not_payable"}


def test_an_order_past_its_window_is_refused_with_payment_window_expired():
    order = _pending_order()
    Order.objects.filter(pk=order.pk).update(
        created_at=timezone.now() - timedelta(days=30)
    )
    order.refresh_from_db()

    response = _ask_for_a_session(order)

    assert response.status_code == 400, response.data
    assert response.json() == {
        "detail": (
            "The time to pay for this order has run out. Place a new order "
            "from your cart."
        ),
        "code": "payment_window_expired",
    }


def test_an_offline_order_is_refused_with_order_not_online_payment():
    order = _pending_order(pay_way=PayWayFactory.create_offline_payment())

    response = _ask_for_a_session(order)

    assert response.status_code == 400, response.data
    assert response.json() == {
        "detail": "This order is not configured for online payments.",
        "code": "order_not_online_payment",
    }


def test_an_unconfigured_provider_is_refused_with_pay_way_unavailable():
    order = _pending_order()

    response = _ask_for_a_session(order, configured=False)

    assert response.status_code == 400, response.data
    assert response.json() == {
        "detail": "This payment method is not available for this store.",
        "code": "pay_way_unavailable",
    }


def test_the_gates_answer_before_the_body_is_read():
    """An order that cannot be paid answers its refusal, not the 400 of a
    body that names no URLs."""
    order = _pending_order(payment_status=PaymentStatus.COMPLETED)
    client = APIClient(HTTP_ACCEPT_LANGUAGE="en")
    client.force_authenticate(user=order.user)

    response = client.post(
        reverse("order-create-checkout-session", kwargs={"pk": order.pk}),
        {},
        format="json",
    )

    assert response.status_code == 400, response.data
    assert response.json()["code"] == "order_not_payable"


def test_a_payment_being_confirmed_is_409_with_retry_after():
    order = _pending_order()
    provider = _provider()
    provider.live_checkout_session.side_effect = PaymentInProgressError("paid")

    response = _ask_for_a_session(order, provider)

    assert response.status_code == 409, response.data
    assert response.json() == {
        "detail": (
            "A payment for this order was received and is being confirmed. "
            "Do not pay again."
        ),
        "code": "payment_in_progress",
    }
    assert response["Retry-After"] == "10"
    provider.create_checkout_session.assert_not_called()


def test_a_provider_that_cannot_answer_is_503_with_retry_after():
    order = _pending_order()
    provider = _provider()
    provider.live_checkout_session.side_effect = PaymentStatusUnavailableError(
        "viva"
    )

    response = _ask_for_a_session(order, provider)

    assert response.status_code == 503, response.data
    assert response.json() == {
        "detail": (
            "The payment provider cannot be reached right now. Try again "
            "in a moment."
        ),
        "code": "payment_provider_unavailable",
    }
    assert response["Retry-After"] == "30"
    provider.create_checkout_session.assert_not_called()


def test_a_refused_session_carries_the_providers_error():
    order = _pending_order()
    provider = _provider()
    provider.create_checkout_session.return_value = (
        False,
        {"error": "card_declined", "details": {"field": "amount"}},
    )

    response = _ask_for_a_session(order, provider)

    assert response.status_code == 400, response.data
    assert response.json() == {
        "detail": "Failed to create checkout session.",
        "error": {"error": "card_declined", "details": {"field": "amount"}},
        "code": "checkout_session_failed",
    }
    order.refresh_from_db()
    assert not order.metadata
    provider.record_checkout_session.assert_not_called()
