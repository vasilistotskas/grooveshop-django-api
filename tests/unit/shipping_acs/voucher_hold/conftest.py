"""Voucher requests wait while ACS is failing (#631).

After #626 a voucher request whose answer is lost is never sent again;
staff check that order at the ACS portal. In an ACS outage every order
of the outage would end that way, one check each. So the first lost
answer begins an ``AcsVoucherHold`` for the store: nothing more is sent
to ``ACS_Create_Voucher``, the orders are marked as held (nothing
reached ACS, so they are not of unknown outcome), and
``issue_held_acs_vouchers`` sends them once ACS answers again, one
request first.

ACS is the HTTP session here: the assertions are on what was POSTed.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from emails import send
from shipping_acs import client as acs_client
from shipping_acs.client import AcsClient
from tests.unit.shipping_acs.voucher_hold import support


@pytest.fixture
def acs(monkeypatch):
    remote = support.Acs()

    def client() -> AcsClient:
        return AcsClient(
            api_key="TEST_API_KEY",
            company_id="TEST_COMPANY",
            company_password="TEST_PASS",
            user_id="TEST_USER",
            user_password="TEST_USER_PASS",
            billing_code="TEST_BILLING",
            api_base_url="https://example/acs",
            session=remote,
        )

    monkeypatch.setattr(acs_client, "AcsClient", client)
    with patch("shipping_acs.config.is_configured", return_value=True):
        yield remote


@pytest.fixture
def sent():
    with patch.object(send, "send_email") as send_email:
        yield send_email
