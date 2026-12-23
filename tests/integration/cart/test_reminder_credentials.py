"""The run of the checkout emails when the store's own mail credentials are
refused (django#1215): every email of it would fail the same way, and a login
repeated with a wrong password can lock the mail account."""

from __future__ import annotations

import logging
import smtplib
from unittest.mock import patch

import pytest

from cart.models import Cart, CheckoutVisit
from emails.log import describe_failure
from order.tasks.periodic import send_checkout_abandonment_emails
from tests.utils.checkout_reminders import (
    left_checkout,
    set_reminder_hours,
    tick,
    told_of_consent,
)
from tests.utils.emails import resend_answered

pytestmark = pytest.mark.django_db

REFUSED = [
    smtplib.SMTPAuthenticationError(535, b"bad credentials"),
    resend_answered(401),
]


@pytest.fixture(autouse=True)
def steps():
    set_reminder_hours(1, 24)


def leave(address: str) -> CheckoutVisit:
    cart = Cart.objects.create()
    assert tick(cart, email=address).status_code == 204
    return left_checkout(cart, hours_ago=1)


def run_refused(error: Exception, caplog) -> tuple[int, list[str]]:
    """How many sends a run attempts, and the errors it logs."""
    caplog.clear()
    with (
        caplog.at_level(logging.ERROR, logger="order.tasks.periodic"),
        patch("emails.transport.deliver", side_effect=error) as deliver,
    ):
        assert send_checkout_abandonment_emails.run() == 0
    return deliver.call_count, [
        record.getMessage()
        for record in caplog.records
        if record.name == "order.tasks.periodic"
    ]


@pytest.mark.parametrize("error", REFUSED, ids=describe_failure)
def test_it_ends_at_the_first_reminder(caplog, error):
    for address in ("one@example.com", "two@example.com"):
        told_of_consent(leave(address))
    leave("untold@example.com")

    attempts, logged = run_refused(error, caplog)

    assert attempts == 1
    assert logged == [
        (
            "Checkout reminders: the run ends, the store's mail credentials "
            f"are refused: {describe_failure(error)}"
        )
    ]
    assert set(
        CheckoutVisit.objects.values_list("last_step_hours", "last_sent_at")
    ) == {(0, None)}
    assert send_checkout_abandonment_emails.run() == 3


@pytest.mark.parametrize("error", REFUSED, ids=describe_failure)
def test_it_ends_at_the_first_notice(caplog, error):
    for address in ("one@example.com", "two@example.com"):
        leave(address)

    attempts, logged = run_refused(error, caplog)

    assert attempts == 1
    assert logged == [
        (
            "Consent notices: the run ends, the store's mail credentials are "
            f"refused: {describe_failure(error)}"
        )
    ]
    assert send_checkout_abandonment_emails.run() == 2
