"""Purchase-at-creation policy for EVERY ``PaySettlement`` value.

Covers ``src/meta_capi/signals.py``: ``_on_order_created`` schedules Purchase
immediately for any settlement other than ``ONLINE`` (the provider webhook
covers online payments), and ``_on_order_refunded`` forwards the amount.
The existing ``test_signals.py`` pins COURIER_CASH, ONLINE and a missing
pay-way; this module pins the remaining members and guards the enum.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import pytest
from djmoney.money import Money

from meta_capi.signals import (
    _on_order_created,
    _on_order_paid,
    _on_order_refunded,
)
from pay_way.enum.settlement import PaySettlement
from pay_way.models import PayWay

_EXPECT_PURCHASE_AT_CREATION = {
    PaySettlement.ONLINE: False,
    PaySettlement.COURIER_CASH: True,
    PaySettlement.CARRIER_TERMINAL: True,
    PaySettlement.OFFLINE_TRANSFER: True,
}


def test_policy_table_covers_every_settlement():
    # A new PaySettlement member must get an explicit decision here.
    assert set(_EXPECT_PURCHASE_AT_CREATION) == set(PaySettlement)


@pytest.mark.parametrize(
    ("settlement", "expect_purchase"),
    list(_EXPECT_PURCHASE_AT_CREATION.items()),
    ids=[s.value for s in _EXPECT_PURCHASE_AT_CREATION],
)
def test_order_created_schedules_purchase_per_settlement(
    settlement, expect_purchase
):
    order = SimpleNamespace(id=41, pay_way=PayWay(settlement=settlement))

    with (
        mock.patch("meta_capi.signals.schedule_purchase") as purchase,
        mock.patch("meta_capi.signals.schedule_initiate_checkout") as ic,
    ):
        _on_order_created(sender=None, order=order)

    ic.assert_called_once_with(41)
    if expect_purchase:
        purchase.assert_called_once_with(41)
    else:
        purchase.assert_not_called()


@pytest.mark.parametrize(
    ("settlement", "expect_purchase_at_creation"),
    list(_EXPECT_PURCHASE_AT_CREATION.items()),
    ids=[s.value for s in _EXPECT_PURCHASE_AT_CREATION],
)
def test_order_paid_schedules_purchase_only_for_online_settlement(
    settlement, expect_purchase_at_creation
):
    order = SimpleNamespace(id=42, pay_way=PayWay(settlement=settlement))

    with mock.patch("meta_capi.signals.schedule_purchase") as purchase:
        _on_order_paid(sender=None, order=order)

    if expect_purchase_at_creation:
        purchase.assert_not_called()
    else:
        purchase.assert_called_once_with(42)


def test_order_refunded_schedules_refund_with_its_ledger_row_and_amount():
    with mock.patch("meta_capi.signals.schedule_refund") as refund:
        _on_order_refunded(
            sender=None,
            order=SimpleNamespace(id=43),
            amount=Money(Decimal("9.99"), "EUR"),
            refund=SimpleNamespace(pk=430),
        )

    refund.assert_called_once_with(43, 430, Decimal("9.99"))


def test_order_refunded_without_an_amount_is_an_error():
    """``amount`` is part of the signal's contract: a sender that leaves it
    out fails loudly, it is not read as a refund of "everything"."""
    with pytest.raises(TypeError, match="amount"):
        _on_order_refunded(
            sender=None,
            order=SimpleNamespace(id=43),
            refund=SimpleNamespace(pk=430),
        )
