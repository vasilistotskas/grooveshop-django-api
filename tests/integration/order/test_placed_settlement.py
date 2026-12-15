"""An order keeps how it was placed to be paid.

``Order.placed_settlement`` is the ``settlement`` of the order's pay way when
the order is inserted, by every writer: checkout, any ``save`` of a new row
(the admin's add form, the factories) and the demo seeder's ``bulk_create``,
which skips ``save``. Moving the order to another pay way later moves
nothing, and ``Order.placed_offline`` is the one rule the ad-platform senders
read.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from django.utils import timezone
from djmoney.money import Money

from devtools.demo_orders import FixtureLine, FixtureOrder, create_orders
from order.enum.status import OrderStatus
from order.factories import OrderFactory
from order.models import Order
from pay_way.enum.settlement import PaySettlement
from product.factories import ProductFactory
from tests.utils.orders import checkout_order, pay_way_for, switch_pay_way

pytestmark = pytest.mark.django_db

_OFFLINE = {
    PaySettlement.ONLINE: False,
    PaySettlement.COURIER_CASH: True,
    PaySettlement.CARRIER_TERMINAL: True,
    PaySettlement.OFFLINE_TRANSFER: True,
}


def _stored(order: Order) -> str:
    return Order.objects.values_list("placed_settlement", flat=True).get(
        pk=order.pk
    )


def test_the_table_covers_every_settlement():
    # A new PaySettlement member must get an explicit decision here.
    assert set(_OFFLINE) == set(PaySettlement)


@pytest.mark.parametrize(
    ("settlement", "offline"),
    list(_OFFLINE.items()),
    ids=[s.value for s in _OFFLINE],
)
def test_placed_offline_is_every_settlement_but_online(settlement, offline):
    order = OrderFactory(num_order_items=0, pay_way=pay_way_for(settlement))

    assert order.placed_offline is offline


class TestEveryWriterSnapshotsTheSettlement:
    @pytest.mark.parametrize("settlement", list(PaySettlement))
    def test_checkout_stores_the_settlement_of_the_pay_way_chosen(
        self, settlement
    ):
        order = checkout_order(settlement)

        assert _stored(order) == settlement

    @pytest.mark.parametrize("settlement", list(PaySettlement))
    def test_any_new_row_saved_takes_its_pay_ways_settlement(self, settlement):
        order = OrderFactory(num_order_items=0, pay_way=pay_way_for(settlement))

        assert _stored(order) == settlement

    def test_an_order_without_a_pay_way_is_placed_online(self):
        order = OrderFactory(num_order_items=0, pay_way=None)

        assert _stored(order) == PaySettlement.ONLINE
        assert order.placed_offline is False

    def test_the_bulk_seeder_snapshots_it_too(self):
        pay_way = pay_way_for(PaySettlement.OFFLINE_TRANSFER)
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
                        "pay_way": pay_way,
                    },
                    lines=[
                        FixtureLine(
                            product=ProductFactory(active=True),
                            quantity=1,
                            price=Money("10.00", "EUR"),
                        )
                    ],
                    placed_at=timezone.make_aware(datetime(2026, 11, 1, 12)),
                )
            ]
        )

        assert _stored(order) == PaySettlement.OFFLINE_TRANSFER


class TestLaterChangesMoveNothing:
    @pytest.mark.parametrize(
        ("placed", "switched_to"),
        [
            (PaySettlement.ONLINE, PaySettlement.OFFLINE_TRANSFER),
            (PaySettlement.COURIER_CASH, PaySettlement.ONLINE),
        ],
    )
    def test_switching_the_pay_way_keeps_how_it_was_placed(
        self, placed, switched_to
    ):
        order = OrderFactory(num_order_items=0, pay_way=pay_way_for(placed))

        switch_pay_way(order, switched_to)
        order.refresh_from_db()
        order.save()

        assert _stored(order) == placed
        assert order.pay_way.settlement == switched_to

    def test_deleting_the_pay_way_keeps_how_it_was_placed(self):
        pay_way = pay_way_for(PaySettlement.COURIER_CASH)
        order = OrderFactory(num_order_items=0, pay_way=pay_way)

        pay_way.delete()
        order.refresh_from_db()

        assert order.pay_way is None
        assert order.placed_offline is True
