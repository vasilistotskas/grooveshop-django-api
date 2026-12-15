"""A refund Stripe reports failed, delivered on the platform's host.

dj-stripe handles a webhook in one transaction, opened before the handler
enters the store's schema, so what the handler defers to the commit runs back
in ``public``, where no order table exists. The main suite runs every table in
one schema and cannot see it.
"""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from django.db import connection
from django_tenants.utils import tenant_context
from djstripe.models import Event

from order.enum.withdrawal import OrderWithdrawalStatus
from order.refunds.service import RefundService
from order.webhooks.stripe.refunds import handle_stripe_refund_failed
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.withdrawals import accepted_statement, stripe_withdrawal_order


@pytest.mark.django_db
def test_the_statement_is_reopened_in_its_store(
    mt_tenant, django_capture_on_commit_callbacks
):
    with tenant_context(mt_tenant):
        order = stripe_withdrawal_order(1)
        item = order.items.get()
        statement = accepted_statement(order, (item, 1))
        with (
            django_capture_on_commit_callbacks(execute=True),
            FakeStripeRefunds() as stripe_api,
        ):
            RefundService.refund_order(
                order, lines=[(item, 1)], withdrawal=statement
            )
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED
    [refund] = stripe_api.created
    event = Mock(spec=Event)
    event.id = f"evt_{refund.id}"
    event.type = "refund.failed"
    event.data = {
        "object": {
            "id": refund.id,
            "object": "refund",
            "status": "failed",
            "amount": 1000,
            "currency": "eur",
            "payment_intent": order.payment_id,
            "metadata": {"tenant_schema": mt_tenant.schema_name},
        }
    }
    connection.set_schema_to_public()

    with (
        FakeStripeRefunds(),
        patch("order.webhooks.stripe.refunds.send"),
        patch(
            "order.webhooks.stripe.refunds.StripePaymentProvider"
            ".retrieve_refund",
            return_value=Mock(status="failed"),
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        handle_stripe_refund_failed(sender=None, event=event)

    with tenant_context(mt_tenant):
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.ACCEPTED
