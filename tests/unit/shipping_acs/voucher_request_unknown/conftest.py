"""A voucher request whose outcome is unknown is never sent again (#622).

ACS's manual gives ``ACS_Create_Voucher`` no idempotency key and no
duplicate error, and no call finds a voucher by our reference before it is
on a pickup list (April 2026 edition, p. 7-9 and 21-22). A create whose
answer was lost (read timeout, a connection dropped after the request, a
5xx, an unreadable 200, a worker that died before saving) may have minted
a voucher, and a second create mints another one (stage order 682,
2026-04-29). So such a request becomes a durable state on the shipment
that no caller sends through: not the task's retries, not a re-dispatch,
not "Issue ACS voucher now". Staff resolve it: adopt the voucher ACS holds,
or state that there is none and request again.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from emails import send
from shipping_acs import client as acs_client
from tests.unit.shipping_acs.voucher_request_unknown import support


@pytest.fixture
def acs(monkeypatch):

    support.Acs.creates = []
    support.Acs.first_error = support.lost_answer()
    support.Acs.summaries = {}
    support.Acs.deleted = []
    support.Acs.delete_error = None
    monkeypatch.setattr(acs_client, "AcsClient", support.Acs)
    return support.Acs


@pytest.fixture
def sent():
    """Every operational mail the ACS service sends, by type."""
    with patch.object(send, "send_email") as send_email:
        yield send_email
