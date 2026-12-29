"""A staff member's own two-step verification, on a store host and on the
platform's.

The account, its authenticator rows and its staff tokens are in PUBLIC; the
page runs under the store's schema, where its session is kept and where the
account's number may be a SHOPPER's, with an authenticator of their own. The
main suite runs every table in one schema and cannot tell them apart.
"""

from __future__ import annotations

from io import StringIO
from types import SimpleNamespace

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.urls import reverse
from django_tenants.test.client import TenantClient
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)

from admin import staff_mfa
from admin.staff_mfa import Step
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tenant.models import (
    PlatformStaffToken,
    Tenant,
    TenantDomain,
    UserTenantMembership,
)
from tests.utils.totp import frozen_totp_clock, totp_code
from user.models import UserAccount

pytestmark = pytest.mark.django_db

SHARED_ID = 900_527
PLATFORM_DOMAIN = "platform-mfa-mt.test"


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    cache.clear()
    mail.outbox.clear()

    def run_like_a_worker(task, args=None, kwargs=None, **options):
        """In the schema pinned at the call, with the store's row bound, as a
        worker does; an eager task would run in public."""
        schema = connection.schema_name
        context = (
            schema_context(schema)
            if schema == get_public_schema_name()
            else tenant_context(Tenant.objects.get(schema_name=schema))
        )
        with context:
            task.run(*(args or ()), **(kwargs or {}))

    monkeypatch.setattr(
        staff_mfa,
        "tenant_celery",
        SimpleNamespace(dispatch_on_commit=run_like_a_worker),
    )
    with frozen_totp_clock():
        yield
    connection.set_schema_to_public()


def _enrol(user) -> tuple[str, list[str]]:
    secret = generate_totp_secret()
    TOTP.activate(user, secret)
    return secret, RecoveryCodes.activate(user).generate_codes()


def _rows(user_id) -> list[tuple[int, str, dict]]:
    return list(
        Authenticator.objects.filter(user_id=user_id)
        .order_by("pk")
        .values_list("pk", "type", "data")
    )


class Member:
    def __init__(self, tenant, **kwargs):
        with schema_context(get_public_schema_name()):
            self.user = UserAccount.objects.create_user(
                id=SHARED_ID,
                email="mt-mfa-member@example.com",
                password="Old-passw0rd-of-the-staff!",
                is_staff=True,
                **kwargs,
            )
            self.secret, self.codes = _enrol(self.user)
            if tenant is not None:
                UserTenantMembership.objects.create(
                    user=self.user,
                    tenant=tenant,
                    role=TenantMembershipRole.STAFF,
                    is_active=True,
                )

    def browser(self, tenant) -> TenantClient:
        client = TenantClient(tenant)
        with schema_context(tenant.schema_name):
            client.force_login(self.user, backend=PLATFORM_STAFF_BACKEND_PATH)
        return client

    def rows(self):
        with schema_context(get_public_schema_name()):
            return _rows(SHARED_ID)


@pytest.fixture
def member(mt_tenant):
    return Member(mt_tenant)


@pytest.fixture
def platform_host(mt_public_tenant):
    with schema_context(get_public_schema_name()):
        TenantDomain.objects.get_or_create(
            domain=PLATFORM_DOMAIN,
            defaults={"tenant": mt_public_tenant, "is_primary": True},
        )
    return mt_public_tenant


STORE_PAGE = "admin:two_step_verification"


def _page(platform=False) -> str:
    return reverse(
        STORE_PAGE,
        urlconf=settings.PUBLIC_SCHEMA_URLCONF
        if platform
        else settings.ROOT_URLCONF,
    )


def _connect(client, code, *, platform=False):
    url = _page(platform)
    form = client.post(
        url,
        {"step_posted": "code", "action": "connect", "otp_code": code},
        follow=True,
    ).context["form"]
    assert form.step is Step.ENROL, form.errors
    secret = form.enrolment.secret
    form = client.post(
        url,
        {"step_posted": "enrol", "otp_code": totp_code(secret)},
        follow=True,
    ).context["form"]
    assert form.step is Step.RECOVERY, form.errors
    return secret, form.recovery_codes


def test_a_shopper_with_the_same_number_keeps_their_app(mt_tenant, member):
    with schema_context(mt_tenant.schema_name):
        shopper = UserAccount.objects.create_user(
            id=SHARED_ID,
            email="mt-mfa-shopper@example.com",
            password="Sh0pper-passw0rd!",
        )
        _enrol(shopper)
        theirs = _rows(SHARED_ID)
        stamp = shopper.security_stamp
    before = member.rows()
    client = member.browser(mt_tenant)

    page = client.get(_page())
    _secret, codes = _connect(client, member.codes[0])

    assert page.context["overview"].codes_left == 10
    with schema_context(mt_tenant.schema_name):
        assert _rows(SHARED_ID) == theirs
        shopper.refresh_from_db()
        assert shopper.security_stamp == stamp == ""
    after = member.rows()
    assert len(after) == 2
    assert not {pk for pk, *_ in after} & {pk for pk, *_ in before}
    assert len(codes) == 10


def test_a_shoppers_session_does_not_open_it(mt_tenant, member):
    with schema_context(mt_tenant.schema_name):
        shopper = UserAccount.objects.create_user(
            id=SHARED_ID,
            email="mt-mfa-shopper@example.com",
            password="Sh0pper-passw0rd!",
            is_staff=True,
            is_superuser=True,
        )
        client = TenantClient(mt_tenant)
        client.force_login(
            shopper, backend="django.contrib.auth.backends.ModelBackend"
        )
    before = member.rows()

    answers = [
        client.get(_page()),
        client.post(
            _page(),
            {
                "step_posted": "code",
                "action": "connect",
                "otp_code": member.codes[0],
            },
        ),
    ]

    assert [answer.status_code for answer in answers] == [302, 302]
    assert all("/login/" in answer["Location"] for answer in answers)
    assert member.rows() == before


def test_the_sessions_on_every_other_host_end(mt_tenant, mt_tenant_b, member):
    with schema_context(get_public_schema_name()):
        UserTenantMembership.objects.create(
            user=member.user,
            tenant=mt_tenant_b,
            role=TenantMembershipRole.STAFF,
            is_active=True,
        )
        PlatformStaffToken.objects.create(member.user)
    here, there = member.browser(mt_tenant), member.browser(mt_tenant_b)
    assert there.get(_page()).status_code == 200

    _connect(here, member.codes[0])

    assert here.get(_page()).status_code == 200
    assert there.get(_page()).status_code == 302
    with schema_context(get_public_schema_name()):
        assert not PlatformStaffToken.objects.filter(user_id=SHARED_ID).exists()


def test_the_email_speaks_the_stores_language_and_links_to_its_admin(
    mt_tenant, member
):
    client = member.browser(mt_tenant)

    _connect(client, member.codes[0])

    (message,) = mail.outbox
    name = mt_tenant.store_name or mt_tenant.name
    assert message.to == ["mt-mfa-member@example.com"]
    assert mt_tenant.default_locale == "el"
    assert message.subject == f"Άλλαξε η επαλήθευση σε δύο βήματα: {name}"
    domain = client.tenant.get_primary_domain().domain
    assert f"http://{domain}/admin/password_reset/" in message.body
    with schema_context(get_public_schema_name()):
        assert settings.DEFAULT_FROM_EMAIL in message.from_email


def test_a_superuser_changes_theirs_on_the_platform_host(platform_host):
    member = Member(None, is_superuser=True)
    client = member.browser(platform_host)

    page = client.get(_page(platform=True))
    links = [link["link"] for link in page.context["account_links"]]
    secret, _codes = _connect(client, member.codes[0], platform=True)

    assert page.status_code == 200
    assert _page(platform=True) in links
    with schema_context(get_public_schema_name()):
        app = Authenticator.objects.get(user_id=SHARED_ID, type="totp")
        assert app.wrap().validate_code(totp_code(secret)) is False, (
            "the code that connected the app is spent"
        )
    (message,) = mail.outbox
    assert f"http://{PLATFORM_DOMAIN}" in message.body


@pytest.mark.parametrize("superuser", [False, True], ids=["member", "platform"])
def test_a_removal_at_a_terminal_links_to_the_persons_own_admin(
    mt_tenant, superuser
):
    member = Member(None if superuser else mt_tenant, is_superuser=superuser)
    client = member.browser(mt_tenant)

    call_command("reset_staff_mfa", member.user.email, stdout=StringIO())

    assert member.rows() == []
    assert client.get(_page()).status_code == 302
    (message,) = mail.outbox
    store_admin = f"https://api.{mt_tenant.get_primary_domain().domain}/"
    platform_admin = f"{settings.API_BASE_URL.rstrip('/')}/"
    assert (store_admin in message.body) is not superuser
    assert (platform_admin in message.body) is superuser
    assert "password_reset/" in message.body
