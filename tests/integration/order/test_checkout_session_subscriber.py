"""Whom the provider's checkout session is linked to: the signed-in customer,
never a platform identity."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from rest_framework import status
from rest_framework.test import APIClient

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.payments.start import HostedCheckout, PaymentStartService
from pay_way.factories import PayWayFactory
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("caller", ["customer", "staff"])
def test_only_a_customer_is_the_checkout_subscriber(caller):
    order = OrderFactory(
        user=UserAccountFactory(num_addresses=0),
        num_order_items=0,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        pay_way=PayWayFactory.create_online_payment(),
        payment_id="",
    )
    tenant = store_tenant("checkout_subscriber")
    user = order.user if caller == "customer" else store_staff(tenant)
    client = APIClient()
    client.force_authenticate(user=user)
    checkout = HostedCheckout(
        session_id="cs_1",
        checkout_url="https://pay.example/cs_1",
        status="created",
        amount=Money("10.00", "EUR"),
        provider="stripe",
        expires_at=timezone.now(),
    )

    previous = bind_store_tenant(tenant)
    try:
        with (
            patch.object(PaymentStartService, "hosted_checkout_provider"),
            patch.object(
                PaymentStartService,
                "open_hosted_checkout",
                return_value=checkout,
            ) as opened,
        ):
            response = client.post(
                reverse("order-create-checkout-session", args=[order.pk]),
                {
                    "success_url": "https://shop.example/ok",
                    "cancel_url": "https://shop.example/no",
                },
                format="json",
            )
    finally:
        unbind_store_tenant(previous)

    assert response.status_code == status.HTTP_200_OK
    expected = order.user_id if caller == "customer" else None
    assert opened.call_args.kwargs["subscriber_id"] == expected
