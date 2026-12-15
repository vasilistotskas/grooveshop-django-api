"""Tests for the meta_capi signal receivers' dispatch policy.

The load-bearing rule: Purchase is scheduled at ORDER CREATION for an order
PLACED offline (COD — the confirmation page is the conversion and no
payment webhook ever fires at purchase time), while an order placed online
waits for ``order_paid`` from the provider webhook. ``order_paid`` skips an
order placed offline so switching CAPI on between placement and the
courier's remittance cannot send the purchase days late with the
remittance time.

"Placed" is what the order was placed under (``Order.placed_settlement``),
not its pay way when the event fires: staff can move an unpaid order to
another pay way, and the purchase still goes once, at the moment that fits
how it was placed.
"""

from __future__ import annotations

from unittest import mock

import pytest

from meta_capi.signals import _on_order_created, _on_order_paid
from order.factories.order import OrderFactory
from pay_way.enum.settlement import PaySettlement
from tests.utils.orders import pay_way_for, switch_pay_way

pytestmark = pytest.mark.django_db


def _order(settlement: PaySettlement):
    return OrderFactory(num_order_items=0, pay_way=pay_way_for(settlement))


@pytest.fixture
def schedule_mocks():
    with (
        mock.patch("meta_capi.signals.schedule_purchase") as purchase,
        mock.patch("meta_capi.signals.schedule_initiate_checkout") as ic,
    ):
        yield purchase, ic


@pytest.fixture
def place(schedule_mocks):
    """Place an order under a pay way (``None``: under none), with the
    senders' mocks untouched by it: the factory sends ``order_created``
    itself, under the patch."""
    purchase, ic = schedule_mocks

    def place(settlement: PaySettlement | None):
        order = OrderFactory(
            num_order_items=0,
            pay_way=None if settlement is None else pay_way_for(settlement),
        )
        purchase.reset_mock()
        ic.reset_mock()
        return order

    return place


class TestOrderCreatedDispatchPolicy:
    def test_an_order_placed_offline_schedules_purchase_and_initiate_checkout(
        self, schedule_mocks, place
    ):
        purchase, ic = schedule_mocks
        order = place(PaySettlement.COURIER_CASH)

        _on_order_created(sender=None, order=order)

        ic.assert_called_once_with(order.id)
        purchase.assert_called_once_with(order.id)

    def test_an_order_placed_online_does_not_schedule_purchase(
        self, schedule_mocks, place
    ):
        purchase, ic = schedule_mocks
        order = place(PaySettlement.ONLINE)

        _on_order_created(sender=None, order=order)

        ic.assert_called_once_with(order.id)
        purchase.assert_not_called()

    def test_an_order_without_a_pay_way_does_not_schedule_purchase(
        self, schedule_mocks, place
    ):
        purchase, ic = schedule_mocks
        order = place(None)

        _on_order_created(sender=None, order=order)

        ic.assert_called_once_with(order.id)
        purchase.assert_not_called()


class TestOrderPaidDispatch:
    def test_an_order_placed_online_schedules_purchase(
        self, schedule_mocks, place
    ):
        purchase, _ic = schedule_mocks
        order = place(PaySettlement.ONLINE)

        _on_order_paid(sender=None, order=order)

        purchase.assert_called_once_with(order.id)

    def test_an_order_placed_offline_does_not_schedule_purchase(
        self, schedule_mocks, place
    ):
        purchase, _ic = schedule_mocks
        order = place(PaySettlement.COURIER_CASH)

        _on_order_paid(sender=None, order=order)

        purchase.assert_not_called()

    def test_an_order_without_a_pay_way_schedules_purchase(
        self, schedule_mocks, place
    ):
        purchase, _ic = schedule_mocks
        order = place(None)

        _on_order_paid(sender=None, order=order)

        purchase.assert_called_once_with(order.id)


class TestAnOrderKeepsHowItWasPlaced:
    def test_placed_online_then_switched_offline_is_sent_once_when_paid(
        self, schedule_mocks, place
    ):
        purchase, _ic = schedule_mocks
        order = place(PaySettlement.ONLINE)
        switch_pay_way(order, PaySettlement.OFFLINE_TRANSFER)

        _on_order_created(sender=None, order=order)
        _on_order_paid(sender=None, order=order)

        purchase.assert_called_once_with(order.id)

    def test_placed_offline_then_switched_online_is_sent_once_when_placed(
        self, schedule_mocks, place
    ):
        purchase, _ic = schedule_mocks
        order = place(PaySettlement.COURIER_CASH)
        switch_pay_way(order, PaySettlement.ONLINE)

        _on_order_created(sender=None, order=order)
        _on_order_paid(sender=None, order=order)

        purchase.assert_called_once_with(order.id)
