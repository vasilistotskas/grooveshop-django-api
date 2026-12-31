"""A page builder ticket ends with the sign-in it came from.

It names the staff member, their admin session and the hash it was checked
against, so it opens no editor once that session is gone or their password or
authenticator app changed, on whichever page that happened. An editor that is open
goes on exactly as long as that session does, whatever key the session has. The account is held while the ticket is judged and
the session token written, so a change under way is waited for.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.contrib.auth import SESSION_KEY, get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status

from admin import staff_mfa
from builder import staff_session
from core import tickets
from core.session_store import SessionStore
from tenant import api_tokens
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import StaffTokenScope
from tenant.models import PlatformStaffToken
from tests.utils.concurrency import in_thread
from tests.utils.login import stored_session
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


def _ask_for_new_codes(client: Client, secret: str) -> None:
    _step(client, "code", action="codes", otp_code=totp_code(secret))
    form = _step(client, "new_codes")
    assert form.step is staff_mfa.Step.RECOVERY


def _start_to_connect_an_app(client: Client, secret: str) -> None:
    form = _step(client, "code", action="connect", otp_code=totp_code(secret))
    assert form.step is staff_mfa.Step.ENROL


@pytest.mark.parametrize(
    "start", [_ask_for_new_codes, _start_to_connect_an_app]
)
def test_the_session_that_goes_on_under_a_new_key_keeps_its_editors(
    person, store, start
):
    """The admin gives its session a new key when a change begins; the app and
    the password are the same."""
    secret = generate_totp_secret()
    TOTP.activate(person, secret)
    client = _signed_in(person)
    former = client.session.session_key
    editor, unspent = _editor(client), _ticket_from_the_admin(client)

    start(client, secret)

    assert client.session.session_key != former
    assert _editor_status(editor) == status.HTTP_200_OK
    later = staff_session.open_session(unspent).token
    assert _editor_status(later) == status.HTTP_200_OK
    # And it is still the session's own.
    _sign_out(client)
    assert _editor_status(editor) == status.HTTP_401_UNAUTHORIZED
    assert _editor_status(later) == status.HTTP_401_UNAUTHORIZED


def test_an_editor_asks_while_its_session_gets_a_new_key(
    person, store, monkeypatch
):
    """After its token was read, and before its session is."""
    client = _signed_in(person)
    editor = _editor(client)
    on_route = api_tokens._on_builder_route

    def meanwhile(request):
        session = SessionStore(client.session.session_key)
        assert session.get(SESSION_KEY) == str(person.pk)
        session.cycle_key()
        return on_route(request)

    monkeypatch.setattr(api_tokens, "_on_builder_route", meanwhile)

    assert _editor_status(editor) == status.HTTP_200_OK


def test_an_app_connected_in_the_same_session_ends_its_editors(person, store):
    """The session goes on, with the new app behind it. What it opened with
    the former one does not."""
    secret = generate_totp_secret()
    TOTP.activate(person, secret)
    client = _signed_in(person)
    editor, unspent = _editor(client), _ticket_from_the_admin(client)

    form = _step(client, "code", action="connect", otp_code=totp_code(secret))
    form = _step(client, "enrol", otp_code=totp_code(form.enrolment.secret))
    assert form.step is staff_mfa.Step.RECOVERY

    assert _editor_status(editor) == status.HTTP_401_UNAUTHORIZED
    with pytest.raises(staff_session.InvalidTicket):
        staff_session.open_session(unspent)
    assert _editor_status(_editor(client)) == status.HTTP_200_OK


def test_a_replaced_secret_key_ends_no_admin_session_and_no_editor(
    person, store, settings
):
    client = _signed_in(person)
    former = client.session.session_key
    editor, unspent = _editor(client), _ticket_from_the_admin(client)
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "a-new-secret-key-for-this-test-alone"

    page = reverse("admin:two_step_verification")
    assert client.get(page).status_code == status.HTTP_200_OK
    later = staff_session.open_session(unspent).token
    # What that request saved is enough without the former key.
    settings.SECRET_KEY_FALLBACKS = []
    cache.clear()

    assert client.session.session_key == former
    assert client.get(page).status_code == status.HTTP_200_OK
    assert _editor_status(editor) == status.HTTP_200_OK
    assert _editor_status(later) == status.HTTP_200_OK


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
    user = stamp_platform_identity(
        get_user_model().objects.get(pk=client.session[SESSION_KEY])
    )
    return staff_session.mint_ticket(
        SimpleNamespace(user=user, session=client.session)
    )


def _editor(client: Client) -> str:
    return staff_session.open_session(_ticket_from_the_admin(client)).token


def _editor_status(token: str) -> int:
    return (
        Client()
        .get(
            reverse("builder:staff-session"),
            HTTP_AUTHORIZATION=f"StaffBearer {token}",
        )
        .status_code
    )


def _sign_out(client: Client) -> None:
    client.post(reverse("admin:logout"))


def _sign_in_as_another(client: Client) -> None:
    """In the same browser, without a sign-out."""
    client.force_login(
        UserAccountFactory(num_addresses=0, is_staff=True),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )


def _let_it_expire(client: Client) -> None:
    Session.objects.filter(session_key=client.session.session_key).update(
        expire_date=timezone.now()
    )


@pytest.fixture
def store():
    tenant = store_tenant("ticket_sign_out")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


@pytest.mark.parametrize(
    "end", [_sign_out, _sign_in_as_another, _let_it_expire]
)
def test_an_editor_works_only_while_its_admin_sign_in_exists(
    person, store, end
):
    here, elsewhere = _signed_in(person), _signed_in(person)
    first, second, other = _editor(here), _editor(here), _editor(elsewhere)
    unspent = _ticket_from_the_admin(here)
    _, api_token = PlatformStaffToken.objects.create(person)
    assert _editor_status(first) == status.HTTP_200_OK

    end(here)

    assert _editor_status(first) == status.HTTP_401_UNAUTHORIZED
    assert _editor_status(second) == status.HTTP_401_UNAUTHORIZED
    with pytest.raises(staff_session.InvalidTicket):
        staff_session.open_session(unspent)
    assert _editor_status(other) == status.HTTP_200_OK
    assert _editor_status(api_token) == status.HTTP_200_OK


def test_an_editor_of_no_admin_session_is_refused(person, store):
    """As one opened through a pod of the release before."""
    _, token = PlatformStaffToken.objects.create(
        person, scope=StaffTokenScope.BUILDER
    )

    assert _editor_status(token) == status.HTTP_401_UNAUTHORIZED


def test_a_customers_session_opens_no_editor(person, store):
    """Its id can equal a staff member's: the backend tells them apart."""
    ticket = tickets.mint(
        tickets.BUILDER_EDITOR,
        tickets.StaffSignIn(
            person.pk,
            person.get_session_auth_hash(),
            stored_session(person).session_key,
        ),
        60,
    )

    with pytest.raises(staff_session.InvalidTicket):
        staff_session.open_session(ticket)
