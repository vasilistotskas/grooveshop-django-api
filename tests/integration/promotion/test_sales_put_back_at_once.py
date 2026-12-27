"""Two sales that share a limited promotion are put back at once, on two real
connections: its offers are refreshed whichever commits last."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django_tenants.utils import schema_context
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models import Order
from order.signals import order_sale_restored
from promotion.factories.promotion import PromotionFactory
from promotion.models import PromotionRedemption
from tests.utils.concurrency import START_TIMEOUT_SECONDS, in_thread

pytestmark = pytest.mark.django_db(transaction=True)


def _put_back(order: Order) -> None:
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.DELIVERED, payment_status=PaymentStatus.COMPLETED
    )
    order_sale_restored.send(sender=Order, order=Order.objects.get(pk=order.pk))


def test_neither_sees_the_other_before_it_commits():
    promotion = PromotionFactory(usage_limit_total=2, is_active=True)
    first, second = (
        OrderFactory(
            num_order_items=0,
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.PENDING,
        )
        for _ in range(2)
    )
    for order in (first, second):
        PromotionRedemption.objects.create(
            promotion=promotion, order=order, amount=Money("1.00", "EUR")
        )
    schema = connection.schema_name
    failures: list[BaseException] = []

    def the_other() -> None:
        with schema_context(schema), transaction.atomic():
            _put_back(second)

    with patch("promotion.signals.queue_limit_refresh") as refresh:
        with transaction.atomic():
            _put_back(first)
            in_thread(the_other, failures).finish(START_TIMEOUT_SECONDS)
            assert failures == []
            assert not refresh.called

    refresh.assert_called_once_with(promotion.pk)
