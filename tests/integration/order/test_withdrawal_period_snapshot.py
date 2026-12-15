"""An order keeps the withdrawal period it was placed under.

``Order.withdrawal_period_days`` is ``max(14, RETURN_WINDOW_DAYS)`` read
when the order is inserted, by every writer: checkout, any ``save`` of a new
row (the admin's add form, the factories) and the demo seeder's
``bulk_create``, which skips ``save``. A later change of the store's window
moves none of them.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from djmoney.money import Money

from devtools.demo_orders import FixtureLine, FixtureOrder, create_orders
from order.enum.status import OrderStatus
from order.factories import OrderFactory
from order.models import Order
from order.models.order import WITHDRAWAL_PERIOD_CHECK_CONSTRAINT
from pay_way.enum.settlement import PaySettlement
from product.factories import ProductFactory
from tests.utils.orders import checkout_order
from tests.utils.store_settings import set_store_setting_int

pytestmark = pytest.mark.django_db


def _stored(order: Order) -> int:
    return Order.objects.values_list("withdrawal_period_days", flat=True).get(
        pk=order.pk
    )


class TestEveryWriterSnapshotsThePeriod:
    @pytest.mark.parametrize(
        ("window", "period"), [(0, 14), (14, 14), (21, 21), (45, 45)]
    )
    def test_checkout_stores_the_window_it_was_placed_under(
        self, window, period
    ):
        set_store_setting_int("RETURN_WINDOW_DAYS", window)

        order = checkout_order(PaySettlement.COURIER_CASH)

        assert _stored(order) == period

    def test_a_window_changed_after_checkout_moves_nothing(self):
        set_store_setting_int("RETURN_WINDOW_DAYS", 30)
        order = checkout_order(PaySettlement.COURIER_CASH)

        set_store_setting_int("RETURN_WINDOW_DAYS", 0)
        order.refresh_from_db()
        order.save()

        assert _stored(order) == 30

    def test_any_new_row_saved_takes_the_current_window(self):
        set_store_setting_int("RETURN_WINDOW_DAYS", 60)

        order = OrderFactory(num_order_items=0)

        assert _stored(order) == 60

    def test_the_bulk_seeder_snapshots_it_too(self):
        set_store_setting_int("RETURN_WINDOW_DAYS", 40)
        product = ProductFactory(active=True)
        placed_at = timezone.make_aware(datetime(2026, 11, 1, 12, 0))
        template = OrderFactory.build(num_order_items=0)

        (order,) = create_orders(
            [
                FixtureOrder(
                    fields={
                        "email": template.email,
                        "first_name": template.first_name,
                        "last_name": template.last_name,
                        "street": template.street,
                        "city": template.city,
                        "zipcode": template.zipcode,
                        "phone": template.phone,
                        "status": OrderStatus.DELIVERED,
                    },
                    lines=[
                        FixtureLine(
                            product=product,
                            quantity=1,
                            price=Money("10.00", "EUR"),
                        )
                    ],
                    placed_at=placed_at,
                )
            ]
        )

        assert _stored(order) == 40


class TestTheLawsFloor:
    def test_the_database_refuses_a_period_below_the_laws(self):
        order = OrderFactory(num_order_items=0)

        with pytest.raises(IntegrityError), transaction.atomic():
            Order.objects.filter(pk=order.pk).update(withdrawal_period_days=13)

    def test_the_check_is_valid_not_only_declared(self):
        """``0121`` adds it ``NOT VALID`` and ``0123`` validates it."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT convalidated FROM pg_constraint "
                "WHERE conname = %s AND conrelid = %s::regclass",
                [WITHDRAWAL_PERIOD_CHECK_CONSTRAINT, Order._meta.db_table],
            )
            ((validated,),) = cursor.fetchall()

        assert validated is True
