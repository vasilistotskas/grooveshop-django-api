"""A page builder ticket ends with the sign-in it came from.

It names the staff member and the hash their sessions are checked against, so
it opens no session once their password or their authenticator app changed, on
whichever page that happened. The account is held while the ticket is judged and
the session token written, so a change under way is waited for.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.contrib.auth import SESSION_KEY, get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status

from admin import staff_mfa
from builder import staff_session
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.models import PlatformStaffToken
from tests.utils.concurrency import in_thread
from tests.utils.staff import (
    bind_store_tenant,
    builder_ticket,
    enrol_staff_mfa,
    stamp_platform_identity,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.totp import frozen_totp_clock, totp_code
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

PASSWORD = "S3cure-passw0rd!"
NEW_PASSWORD = "An0ther-passw0rd-2026!"


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    settings.SESSION_ENGINE = "core.session_store"
    cache.clear()
    with frozen_totp_clock():
        yield


@pytest.fixture
def person():
    user = UserAccountFactory(num_addresses=0, is_staff=True, is_superuser=True)
    user.set_password(PASSWORD)
    user.save()
    return stamp_platform_identity(user)


def _signed_in(user) -> Client:
    client = Client()
    client.force_login(user, backend=PLATFORM_STAFF_BACKEND_PATH)
    return client


def _step(client, step, **data):
    return client.post(
        reverse("admin:two_step_verification"),
        {"step_posted": step, **data},
        follow=True,
    ).context["form"]


def _connect_another_app(user) -> None:
    client, code = _signed_in(user), enrol_staff_mfa(user)[0]
    form = _step(client, "code", action="connect", otp_code=code)
    form = _step(client, "enrol", otp_code=totp_code(form.enrolment.secret))
    assert form.step is staff_mfa.Step.RECOVERY


def _change_the_password(user) -> None:
    response = _signed_in(user).post(
        reverse("admin:password_change"),
        {
            "old_password": PASSWORD,
            "new_password1": NEW_PASSWORD,
            "new_password2": NEW_PASSWORD,
        },
    )
    assert response.status_code == status.HTTP_302_FOUND


def _reset_the_password(user) -> None:
    client = Client()
    link = reverse(
        "admin:admin_password_reset_confirm",
        kwargs={
            "uidb64": urlsafe_base64_encode(force_bytes(user.pk)),
            "token": default_token_generator.make_token(user),
        },
    )
    response = client.post(
        client.get(link)["Location"],
        {"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD},
    )
    assert response.status_code == status.HTTP_302_FOUND


@pytest.mark.parametrize(
    "change",
    [_connect_another_app, _change_the_password, _reset_the_password],
)
def test_a_ticket_of_an_earlier_sign_in_opens_nothing(person, change):
    ticket = builder_ticket(person)

    change(person)

    with pytest.raises(staff_session.InvalidTicket):
        staff_session.open_session(ticket)
    assert not PlatformStaffToken.objects.exists()


def test_new_recovery_codes_end_no_ticket(person):
    """They end no sign-in either: the app is the same."""
    client = _signed_in(person)
    secret = generate_totp_secret()
    TOTP.activate(person, secret)
    ticket = builder_ticket(person)
    _step(client, "code", action="codes", otp_code=totp_code(secret))
    form = _step(client, "new_codes")
    assert form.step is staff_mfa.Step.RECOVERY

    session = staff_session.open_session(ticket)

    assert session.staff.staff_id == person.pk


def test_an_account_deleted_meanwhile_is_the_same_refusal(person):
    ticket = builder_ticket(person)
    get_user_model().objects.filter(pk=person.pk).delete()

    with pytest.raises(staff_session.InvalidTicket):
        staff_session.open_session(ticket)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first", ["the change", "the ticket"])
def test_a_ticket_spent_while_the_app_changes_leaves_no_token(
    person, first, monkeypatch
):
    """Whichever holds the account first: the change waits for the token and
    ends it, or the ticket waits for the change and is refused."""
    ticket = builder_ticket(person)
    failures: list[BaseException] = []
    refused: list[bool] = []

    def spend() -> None:
        try:
            staff_session.open_session(ticket)
        except staff_session.InvalidTicket:
            refused.append(True)

    def change() -> None:
        with transaction.atomic():
            staff_mfa.hold_account(person)
            staff_mfa._end_sign_ins(person)

    if first == "the change":
        with transaction.atomic():
            staff_mfa.hold_account(person)
            staff_mfa._end_sign_ins(person)
            waiting = in_thread(spend, failures)
            waited = waiting.blocked_within(20)
        waiting.finish(30)
    else:
        held, go_on = threading.Event(), threading.Event()
        describe = staff_session.describe

        def describe_slowly(user):
            held.set()
            assert go_on.wait(30)
            return describe(user)

        monkeypatch.setattr(staff_session, "describe", describe_slowly)
        spending = in_thread(spend, failures)
        assert held.wait(20), failures
        changing = in_thread(change, failures)
        waited = changing.blocked_within(20)
        go_on.set()
        spending.finish(30)
        changing.finish(30)

    assert failures == []
    assert waited is True
    assert refused == ([True] if first == "the change" else [])
    assert not PlatformStaffToken.objects.exists()


def _ticket_from_the_admin(client: Client) -> str:
    """As "Edit storefront" hands it over."""
    session = SimpleNamespace(session_key=client.session.session_key)
    user = stamp_platform_identity(
        get_user_model().objects.get(pk=client.session[SESSION_KEY])
    )
    return staff_session.mint_ticket(
        SimpleNamespace(user=user, session=session)
    )


def _sign_out(client: Client) -> None:
    assert client.post(reverse("admin:logout")).status_code in {
        status.HTTP_200_OK,
        status.HTTP_302_FOUND,
    }


def _editor_status(token: str) -> int:
    return (
        Client()
        .get(
            reverse("builder:staff-session"),
            HTTP_AUTHORIZATION=f"StaffBearer {token}",
        )
        .status_code
    )


@pytest.fixture
def store():
    tenant = store_tenant("ticket_sign_out")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


def test_a_sign_out_ends_the_editors_opened_from_that_sign_in(person, store):
    here, elsewhere = _signed_in(person), _signed_in(person)
    first, second = (
        staff_session.open_session(_ticket_from_the_admin(here)).token
        for _ in range(2)
    )
    other = staff_session.open_session(_ticket_from_the_admin(elsewhere)).token
    _, api_token = PlatformStaffToken.objects.create(person)
    assert _editor_status(first) == status.HTTP_200_OK

    _sign_out(here)

    assert _editor_status(first) == status.HTTP_401_UNAUTHORIZED
    assert _editor_status(second) == status.HTTP_401_UNAUTHORIZED
    assert _editor_status(other) == status.HTTP_200_OK
    assert _editor_status(api_token) == status.HTTP_200_OK


def test_a_ticket_of_an_admin_session_that_was_signed_out_opens_nothing(
    person, store
):
    client = _signed_in(person)
    ticket = _ticket_from_the_admin(client)

    _sign_out(client)

    with pytest.raises(staff_session.InvalidTicket):
        staff_session.open_session(ticket)
    assert not PlatformStaffToken.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_a_sign_out_while_a_ticket_is_spent_leaves_no_token(
    person, monkeypatch
):
    """It waits for the editor's token to be written, and ends it."""
    client = _signed_in(person)
    ticket = _ticket_from_the_admin(client)
    session_key = client.session.session_key
    failures: list[BaseException] = []
    opened: list[str] = []
    held, go_on = threading.Event(), threading.Event()
    describe = staff_session.describe

    def describe_slowly(user):
        held.set()
        assert go_on.wait(30)
        return describe(user)

    monkeypatch.setattr(staff_session, "describe", describe_slowly)
    spending = in_thread(
        lambda: opened.append(staff_session.open_session(ticket).token),
        failures,
    )
    assert held.wait(20), failures
    leaving = in_thread(
        lambda: staff_session.end_sessions_opened_from(session_key), failures
    )
    waited = leaving.blocked_within(20)
    go_on.set()
    spending.finish(30)
    leaving.finish(30)

    assert failures == []
    assert waited is True
    assert len(opened) == 1
    assert not PlatformStaffToken.objects.exists()
