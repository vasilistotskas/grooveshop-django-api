"""The words stored for a street that has no number are not for the customer."""

from __future__ import annotations

import pytest

from country.address import NO_STREET_NUMBER
from emails.recipients import Recipient
from emails.registry import registry
from emails.render import render
from emails.types import RenderEnv
from order.enum.document_type import OrderDocumentTypeEnum

pytestmark = pytest.mark.django_db

STREET = "Πλατεία Χωριού"
BILLING_STREET = "Πλατεία Δημαρχείου"
RECIPIENT = Recipient("customer@example.test", "en")


def _order_of(obj):
    return getattr(obj, "order", obj)


def _render(key: str, language: str):
    email_type = registry.get(key)
    env = RenderEnv(language=language, recipient=RECIPIENT)
    obj = email_type.sample(env)
    order = _order_of(obj)
    order.street = STREET
    order.street_number = NO_STREET_NUMBER
    order.document_type = OrderDocumentTypeEnum.INVOICE
    order.billing_street = BILLING_STREET
    order.billing_street_number = NO_STREET_NUMBER
    return render(email_type, obj, env)


@pytest.mark.parametrize("language", ["el", "en"])
@pytest.mark.parametrize(
    "key",
    [
        "order.received",
        "order.payment_confirmed",
        "order.shipped",
        "order.delivered",
        "shipping.acs_out_for_delivery",
    ],
)
def test_a_customer_reads_the_street_alone(tenant, key, language):
    email = _render(key, language)

    assert NO_STREET_NUMBER not in email.text + email.html
    assert f"\n{STREET}\n" in email.text
    assert f"{STREET}<br>" in email.html


@pytest.mark.parametrize("key", ["order.received", "order.payment_confirmed"])
def test_an_invoice_address_is_read_alone_too(tenant, key):
    email = _render(key, "en")

    assert f"{BILLING_STREET}, " in email.text
    assert f"{BILLING_STREET}, " in email.html


def test_the_store_is_told_the_number_is_not_missing(tenant):
    email = _render("team.new_order", "el")

    line = f"{STREET} {NO_STREET_NUMBER}"
    assert line in email.text
    assert line in email.html
