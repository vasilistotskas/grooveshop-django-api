"""Lift and test on the platform's shared Resend team, on real schemas.

The platform team's one suppression list holds the address for ``public``
and for every store it sent for, and a removal there lifts that team's rows
in every schema (``events.removed``). So a store on that team lifts only an
address no other schema holds on that team's list
(``emails.lift.held_elsewhere``); a hold of a store's own team counts for
nobody else.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import mock

import pytest
import requests
from django.core.cache import cache
from django.utils import timezone
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)

from emails import lift, optout
from emails.models import EmailSuppression, EmailSuppressionRemoval
from tenant.models import Tenant

PUBLIC = get_public_schema_name()
ADDRESS = "orders@store.test"
STAFF = SimpleNamespace(pk=9130)
PLATFORM = EmailSuppression.Team.PLATFORM
OWN = EmailSuppression.Team.OWN


@pytest.fixture(autouse=True)
def _setup(settings, mt_tenant, mt_tenant_b):
    settings.EMAIL_TRANSPORT = "resend"
    settings.RESEND_API_KEY = "re_platform_key"
    settings.EMAIL_TEST_SENDS_PER_HOUR = 10
    cache.clear()
    Tenant.objects.filter(pk=mt_tenant.pk).update(contact_email=ADDRESS)
    yield
    Tenant.objects.filter(pk=mt_tenant.pk).update(contact_email="")
    for schema in (mt_tenant.schema_name, mt_tenant_b.schema_name, PUBLIC):
        with schema_context(schema):
            EmailSuppression.objects.all().delete()
            EmailSuppressionRemoval.objects.all().delete()


@pytest.fixture
def b_on_its_own_team(mt_tenant_b):
    Tenant.objects.filter(pk=mt_tenant_b.pk).update(
        from_email="orders@brand-b.test", from_email_verified=True
    )
    yield
    Tenant.objects.filter(pk=mt_tenant_b.pk).update(
        from_email="", from_email_verified=False
    )


@pytest.fixture
def delete():
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(
        {"object": "suppression", "id": "s_1", "deleted": True}
    ).encode()
    with mock.patch(
        "emails.resend.requests.delete", return_value=response
    ) as patched:
        yield patched


def _suppressed(schema: str, team: str = PLATFORM) -> EmailSuppression:
    """A row as an event of *team*'s writes it, held from now."""
    with schema_context(schema):
        return EmailSuppression.objects.create(
            address_hash=optout.address_hash(ADDRESS),
            recipient_masked="o***@s***.test",
            reason=EmailSuppression.Reason.PROVIDER,
            scope=EmailSuppression.Scope.ALL,
            team=team,
            held_since=timezone.now(),
        )


def _held(schema: str) -> bool:
    with schema_context(schema):
        return EmailSuppression.objects.filter(
            address_hash=optout.address_hash(ADDRESS)
        ).exists()


def _lift(store: Tenant, row: EmailSuppression) -> None:
    with tenant_context(Tenant.objects.get(pk=store.pk)):
        lift.lift(
            STAFF,
            row,
            version=lift.holds_version(row.address_hash),
            record=lambda rows: None,
        )


@pytest.mark.django_db
@pytest.mark.parametrize("other", ["public", "store_b"])
def test_an_address_another_schema_on_the_team_suppresses_is_refused(
    mt_tenant, mt_tenant_b, delete, other
):
    elsewhere = PUBLIC if other == "public" else mt_tenant_b.schema_name
    _suppressed(elsewhere)
    row = _suppressed(mt_tenant.schema_name)

    with pytest.raises(lift.HeldElsewhere):
        _lift(mt_tenant, row)

    delete.assert_not_called()
    assert _held(mt_tenant.schema_name)
    assert _held(elsewhere)


@pytest.mark.django_db
def test_an_address_only_this_store_suppresses_is_lifted(
    mt_tenant, mt_tenant_b, delete
):
    row = _suppressed(mt_tenant.schema_name)

    _lift(mt_tenant, row)

    delete.assert_called_once()
    assert not _held(mt_tenant.schema_name)


@pytest.mark.django_db
def test_a_store_on_its_own_team_does_not_hold_it_back(
    mt_tenant, mt_tenant_b, delete, b_on_its_own_team
):
    """B's suppression is on B's own team's list, which the platform
    team's removal does not reach."""
    _suppressed(mt_tenant_b.schema_name, OWN)
    row = _suppressed(mt_tenant.schema_name)

    _lift(mt_tenant, row)

    delete.assert_called_once()
    assert not _held(mt_tenant.schema_name)
    assert _held(mt_tenant_b.schema_name)


@pytest.mark.django_db
def test_a_platform_hold_in_a_store_with_its_own_sender_now_holds_it_back(
    mt_tenant, mt_tenant_b, delete, b_on_its_own_team
):
    """B's row was written when the platform's team sent B's mail: the
    removal would lift it too, whoever sends B's mail today."""
    _suppressed(mt_tenant_b.schema_name)
    row = _suppressed(mt_tenant.schema_name)

    with pytest.raises(lift.HeldElsewhere):
        _lift(mt_tenant, row)

    delete.assert_not_called()


@pytest.mark.django_db
def test_a_row_of_ours_alone_elsewhere_does_not_hold_it_back(
    mt_tenant, mt_tenant_b, delete
):
    """A hold no provider has (B put it back after its own lift's test was
    refused) is not on the team's list, and no removal there lifts it."""
    lifted = EmailSuppression(
        address_hash=optout.address_hash(ADDRESS),
        recipient_masked="o***@s***.test",
        reason=EmailSuppression.Reason.HARD_BOUNCE,
        scope=EmailSuppression.Scope.ALL,
        team=PLATFORM,
        held_since=timezone.now(),
    )
    with schema_context(mt_tenant_b.schema_name):
        lift.restore(lifted)
        restored = EmailSuppression.objects.get()
    assert (restored.team, restored.held_since) == ("", None)
    row = _suppressed(mt_tenant.schema_name)

    _lift(mt_tenant, row)

    delete.assert_called_once()
    assert _held(mt_tenant_b.schema_name)
