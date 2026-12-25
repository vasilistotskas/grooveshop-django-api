"""The address newsletters are sent from (``Tenant.newsletter_from_email``)."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError

from tenant.models.tenant_rules import validate_newsletter_sender

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "address", ["", "news@acme.example", "news@ACME.example"]
)
def test_an_address_on_the_verified_domain_is_taken(store, address):
    store.from_email = "orders@acme.example"
    store.newsletter_from_email = address

    validate_newsletter_sender(store)


@pytest.mark.parametrize("own", ["orders@acme.example", ""])
@pytest.mark.parametrize(
    "address", ["news@elsewhere.example", "news@mail.acme.example"]
)
def test_an_address_on_any_other_domain_is_refused(store, own, address):
    store.from_email = own
    store.newsletter_from_email = address

    with pytest.raises(ValidationError) as refused:
        store.clean()

    assert list(refused.value.message_dict) == ["newsletter_from_email"]
