"""The two emails of a withdrawal statement: the acknowledgement on a
durable medium (art. 11a(4) of Directive 2011/83/EU) carries the statement's
content and the date and time it was sent, and the store is told."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from order.models import OrderWithdrawal
from order.tasks.withdrawal import (
    send_withdrawal_alert_email,
    send_withdrawal_received_email,
)
from order.withdrawals.service import WithdrawalService
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.withdrawals import withdrawal_order

pytestmark = pytest.mark.django_db

#: 00:30 on 11 March in Athens: the store's date is not UTC's.
SENT_AT = datetime(2026, 3, 10, 22, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _store():
    previous = bind_store_tenant(
        store_tenant(
            "acme",
            default_locale="en",
            store_name="Acme Gadgets",
            contact_email="shop@acme.test",
            owner_email="",
        )
    )
    yield
    unbind_store_tenant(previous)


@pytest.fixture
def statement(mailoutbox) -> OrderWithdrawal:
    order = withdrawal_order(
        3, email="buyer@example.com", language_code="en", user=None
    )
    item = order.items.get()
    withdrawal = WithdrawalService.submit(
        order,
        key=uuid4(),
        full_name="Maria Papadopoulou",
        lines=[(item.pk, 2)],
        reason="Too <small>",
    )
    OrderWithdrawal.objects.filter(pk=withdrawal.pk).update(
        submitted_at=SENT_AT
    )
    mailoutbox.clear()
    return withdrawal


def _statement_lines(withdrawal: OrderWithdrawal) -> list[str]:
    name = withdrawal.items.get().order_item.product_name
    return [
        f"- Order Number: #{withdrawal.order_id}",
        "- Full name: Maria Papadopoulou",
        "- Sent on: 03/11/2026 12:30 a.m. EET",
        "- Reason: Too <small>",
        f"- {name} x 2",
    ]


def test_the_acknowledgement_carries_the_statement_and_when_it_was_sent(
    statement, mailoutbox
):
    assert send_withdrawal_received_email.run(statement.pk) is True

    (message,) = mailoutbox
    assert message.to == ["buyer@example.com"]
    assert message.subject == (
        f"We received your withdrawal - Order #{statement.order_id}"
    )
    text_lines = message.body.splitlines()
    assert [
        line for line in _statement_lines(statement) if line not in text_lines
    ] == []
    html = message.alternatives[0][0]
    assert "03/11/2026 12:30 a.m. EET" in html
    assert "Too &lt;small&gt;" in html


def test_the_store_is_told_who_withdrew_from_what(statement, mailoutbox):
    assert send_withdrawal_alert_email.run(statement.pk) is True

    (message,) = mailoutbox
    assert message.to == ["shop@acme.test"]
    assert message.subject == (
        f"Withdrawal statement - Order #{statement.order_id}"
    )
    text_lines = message.body.splitlines()
    expected = [*_statement_lines(statement), "- Email: buyer@example.com"]
    assert [line for line in expected if line not in text_lines] == []


def test_a_statement_that_is_gone_mails_nobody(mailoutbox):
    assert send_withdrawal_received_email.run(987654) is False
    assert mailoutbox == []
