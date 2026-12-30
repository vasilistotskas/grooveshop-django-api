"""Authenticator rows are in ``public`` for the staff and in each store's
schema for its customers: the migration and ``rotate_tenant_secrets`` reach
both, and a row no key opens is named with the schema it is in.

The main suite keeps every table in one schema and cannot tell them apart.
"""

from __future__ import annotations

from io import StringIO

import pytest
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings
from django.urls import reverse
from django_tenants.test.client import TenantClient
from django_tenants.utils import get_public_schema_name, schema_context

from admin.staff_mfa import Step
from core.authenticator_secrets import AuthenticatorUnreadable
from core.db.encrypted_fields import decrypt_value
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.authenticators import (
    APP,
    CODES,
    raw_rows,
    row_of,
    under_another_key,
    unencrypted,
)
from tests.utils.migrations import migrate
from tests.utils.totp import frozen_totp_clock, totp_code
from user.models import UserAccount

pytestmark = pytest.mark.django_db

SHARED_ID = 900_548
PASSWORD = "S3cure-passw0rd!"


class Person:
    """An account with an authenticator app, in the schema it is made in; the
    same id in every schema."""

    def __init__(self, schema: str):
        self.schema = schema
        with schema_context(schema):
            self.user = UserAccount.objects.create_user(
                id=SHARED_ID,
                email="mt-authenticator@example.com",
                password=PASSWORD,
            )
            self.secret = generate_totp_secret()
            TOTP.activate(self.user, self.secret)
            codes = RecoveryCodes.activate(self.user)
            self.codes = codes.generate_codes()
            assert codes.validate_code(self.codes[0])

    def bound(self):
        return schema_context(self.schema)

    def assert_encrypted_with_the_code_spent(self) -> None:
        with self.bound():
            app, codes = row_of(self.user, APP), row_of(self.user, CODES)
            assert decrypt_value(app.data["secret"]) == self.secret
            assert not codes.wrap().validate_code(self.codes[0])
            assert codes.wrap().get_unused_codes() == self.codes[1:]


@pytest.fixture
def people(mt_tenant, mt_tenant_b) -> list[Person]:
    return [
        Person(schema)
        for schema in (
            get_public_schema_name(),
            mt_tenant.schema_name,
            mt_tenant_b.schema_name,
        )
    ]


def test_the_migration_converts_the_rows_of_the_schema_it_runs_in(people):
    for person in people:
        with person.bound():
            unencrypted(person.user, APP, CODES)
            stored = raw_rows(person.user)
            # Backwards it leaves the rows as they are.
            migrate(("user", "0047_security_stamp"))
            assert raw_rows(person.user) == stored
            migrate(("user", "0048_encrypt_authenticator_secrets"))
        person.assert_encrypted_with_the_code_spent()


def test_the_command_reaches_the_rows_of_every_schema(people):
    staff, customer, _other = people
    keys = list(settings.FIELD_ENCRYPTION_KEYS)
    with staff.bound():
        keys.append(under_another_key(staff.user, APP))
    with customer.bound():
        keys.append(under_another_key(customer.user, APP, CODES))
    out = StringIO()

    with override_settings(FIELD_ENCRYPTION_KEYS=keys):
        call_command("rotate_tenant_secrets", stdout=out)

    assert (
        "schema(s): re-encrypted 3; 3 already under the primary key."
        in out.getvalue()
    )
    for person in people:
        person.assert_encrypted_with_the_code_spent()


def test_the_command_names_the_schema_of_a_row_no_key_opens(people):
    _staff, customer, other = people
    with customer.bound():
        older = under_another_key(customer.user, APP, CODES)
        stored = raw_rows(customer.user)
    with other.bound():
        under_another_key(other.user, CODES)
        pk = row_of(other.user, CODES).pk

    with (
        override_settings(
            FIELD_ENCRYPTION_KEYS=[*settings.FIELD_ENCRYPTION_KEYS, older]
        ),
        pytest.raises(CommandError) as refused,
    ):
        call_command("rotate_tenant_secrets", stdout=StringIO())

    assert str(refused.value).startswith(
        f"Schema {other.schema}, authenticator {pk}: "
    )
    connection.set_schema_to_public()
    with customer.bound():
        assert raw_rows(customer.user) == stored


def test_the_platform_removes_a_customers_rows_in_the_stores_admin(
    people, mt_tenant
):
    """The way back for a customer whose rows no key opens: there is no
    command for it (``docs/secret-encryption.md``)."""
    staff, customer, _other = people
    with customer.bound():
        under_another_key(customer.user, APP, CODES)
        listed = [row_of(customer.user, kind).pk for kind in (APP, CODES)]
    with staff.bound():
        UserAccount.objects.filter(pk=staff.user.pk).update(
            is_staff=True, is_superuser=True
        )
        staff.user.refresh_from_db()
    browser = TenantClient(mt_tenant)
    with customer.bound():
        browser.force_login(staff.user, backend=PLATFORM_STAFF_BACKEND_PATH)
    page = reverse("admin:mfa_authenticator_changelist")

    menu = browser.get(reverse("admin:index"))
    removed = browser.post(
        page,
        {
            "action": "delete_selected",
            "_selected_action": listed,
            "post": "yes",
        },
    )

    assert page in menu.content.decode()
    assert removed.status_code == 302
    with customer.bound():
        assert raw_rows(customer.user) == ""
    with staff.bound():
        assert row_of(staff.user, APP)


def _logged(caplog) -> list[str]:
    return [
        r.getMessage().partition(" cannot be decrypted")[0]
        for r in caplog.records
        if r.name == "core.adapter"
    ]


class TestAStaffRowReadOnAStoresHost:
    """The page runs in the store's schema, the row is in ``public``."""

    @pytest.fixture(autouse=True)
    def _held_totp_step(self):
        cache.clear()
        with frozen_totp_clock():
            yield

    @pytest.fixture
    def staff(self) -> UserAccount:
        return UserAccount.objects.create_user(
            id=SHARED_ID,
            email="mt-authenticator-staff@example.com",
            password=PASSWORD,
            is_staff=True,
            is_superuser=True,
        )

    def _lose_the_codes(self, staff) -> str:
        with schema_context(get_public_schema_name()):
            under_another_key(staff, CODES)
            return (
                f"Authenticator {row_of(staff, CODES).pk} of schema "
                f"{get_public_schema_name()}"
            )

    def test_the_persons_own_page(self, staff, mt_tenant, caplog):
        TOTP.activate(staff, generate_totp_secret())
        RecoveryCodes.activate(staff)
        named = self._lose_the_codes(staff)
        browser = TenantClient(mt_tenant)
        with schema_context(mt_tenant.schema_name):
            browser.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)

        answer = browser.get(reverse("admin:two_step_verification"))

        assert answer.status_code == 503
        assert _logged(caplog) == [named]

    def test_the_recovery_codes_of_a_sign_in(self, staff, mt_tenant, caplog):
        browser, login = TenantClient(mt_tenant), reverse("admin:login")
        secret = (
            browser.post(
                login,
                {
                    "step": "password",
                    "username": staff.email,
                    "password": PASSWORD,
                },
            )
            .context["form"]
            .enrolment.secret
        )
        shown = browser.post(
            login, {"step": "enrol", "otp_code": totp_code(secret)}
        )
        assert shown.context["form"].step is Step.RECOVERY
        named = self._lose_the_codes(staff)

        answer = browser.get(login, follow=True)

        assert answer.status_code == 503
        assert set(_logged(caplog)) == {named}


def test_the_log_names_the_schema_of_a_row_no_key_opens(people, caplog):
    customer = people[1]
    with customer.bound():
        under_another_key(customer.user, APP)
        app = row_of(customer.user, APP)
        with pytest.raises(AuthenticatorUnreadable):
            app.wrap().validate_code("000000")

    assert _logged(caplog) == [
        f"Authenticator {app.pk} of schema {customer.schema}"
    ]
