"""``PayWay.is_offline_settlement`` across every ``PaySettlement`` value."""

from __future__ import annotations

import pytest

from pay_way.enum.settlement import PaySettlement
from pay_way.models import PayWay

_EXPECT_OFFLINE = {
    PaySettlement.ONLINE: False,
    PaySettlement.COURIER_CASH: True,
    PaySettlement.CARRIER_TERMINAL: True,
    PaySettlement.OFFLINE_TRANSFER: True,
}


def test_offline_table_covers_every_settlement():
    assert set(_EXPECT_OFFLINE) == set(PaySettlement)


@pytest.mark.parametrize(
    ("settlement", "expected"),
    list(_EXPECT_OFFLINE.items()),
    ids=[s.value for s in _EXPECT_OFFLINE],
)
def test_is_offline_settlement(settlement, expected):
    assert PayWay(settlement=settlement).is_offline_settlement is expected
