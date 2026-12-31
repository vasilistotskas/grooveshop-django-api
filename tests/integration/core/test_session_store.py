"""``core.session_store``: what one request saves, a later one keeps.

On the engine production runs; the rest of the suite keeps its sessions in
Django's own (``tests/conftest.py``).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from allauth.account.internal.flows.login import (
    AUTHENTICATION_METHODS_SESSION_KEY,
)
from allauth.core.internal.sessionkit import get_session_user
from django.contrib.sessions.backends.db import SessionStore as DBStore
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import transaction
from rest_framework import status

from core.session_store import SessionStore
from settings.security import SESSION_ENGINE
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.integration.user.test_ended_login_token import (
    PASSWORD,
    WAIT,
    Login,
    _account,
    _call,
    _sign_in,
)
from tests.utils.concurrency import in_thread
from tests.utils.login import stored_session
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _production_engine(settings):
    settings.SESSION_ENGINE = SESSION_ENGINE
    cache.clear()


def _stored() -> str:
    session = SessionStore()
    session["who"] = "customer"
    session.save()
    assert session.session_key
    return session.session_key


def _proofs(login: Login) -> int:
    """How often the session's row says that the customer proved who they are."""
    row = Session.objects.get(session_key=login.session)
    return len(row.get_decoded()[AUTHENTICATION_METHODS_SESSION_KEY])


def test_a_change_saved_while_another_request_reads_the_session_is_kept():
    """The customer proves who they are twice more: the first of the two is
    saved while another request has the session's row in its hands, and the
    second saves the session after both."""
    account = _account()
    login = _sign_in(account)
    at_the_sign_in = _proofs(login)
    read_row = DBStore._get_session_from_db
    failures: list[BaseException] = []
    answers: list[int] = []

    def prove() -> None:
        proof = {"password": PASSWORD}
        answer = _call("post", "/auth/reauthenticate", proof, login.session)
        answers.append(answer.status_code)

    reads: list[None] = []

    def then_another_saves(store):
        row = read_row(store)
        reads.append(None)
        if len(reads) == 1:
            in_thread(prove, failures).finish(WAIT)
        return row

    with patch.object(DBStore, "_get_session_from_db", then_another_saves):
        read = _call("get", "/auth/session", session=login.session)
    prove()

    assert failures == []
    assert read.status_code == status.HTTP_200_OK
    assert answers == [status.HTTP_200_OK] * 2
    assert _proofs(login) == at_the_sign_in + 2


def test_a_held_row_is_read_again():
    key = _stored()
    session = SessionStore(key)
    assert session["who"] == "customer"
    other = SessionStore(key)
    other["who"] = "changed"
    other.save()

    with transaction.atomic():
        assert session.hold_row() is True

    assert session["who"] == "changed"


def test_a_held_row_that_is_gone_leaves_the_loaded_data():
    """An emptied session would make the answer delete the cookie."""
    key = _stored()
    session = SessionStore(key)
    assert session["who"] == "customer"
    SessionStore().delete(key)

    with transaction.atomic():
        assert session.hold_row() is False

    assert session["who"] == "customer"
    assert session.modified is False


def _read_after_a_new_secret_key(settings) -> tuple[SessionStore, SessionStore]:
    """One staff session as two requests at once have read it, each with the
    new hash that Django gave it."""
    person = UserAccountFactory(num_addresses=0, is_staff=True)
    stored = stored_session(person, PLATFORM_STAFF_BACKEND_PATH)
    stored["pending"] = "a step"
    stored.save()
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "a-new-secret-key-for-this-test-alone"
    first, second = (SessionStore(stored.session_key) for _ in range(2))
    for session in (first, second):
        assert get_session_user(session) == person
        assert session.modified is True
        assert session["pending"] == "a step"
    return first, second


def test_a_held_row_keeps_what_another_first_request_saved(settings):
    """Of its own this one keeps the new hash, and nothing else it had read."""
    first, second = _read_after_a_new_secret_key(settings)
    del first["pending"]
    first["later"] = True
    first.save()

    with transaction.atomic():
        assert second.hold_row() is True
        second.save()

    held = SessionStore(second.session_key)
    assert dict(held.items()) == dict(first.items())


def test_a_held_row_takes_the_new_hash_when_no_other_request_saved_it(settings):
    first, second = _read_after_a_new_secret_key(settings)

    with transaction.atomic():
        assert second.hold_row() is True
        second.save()

    settings.SECRET_KEY_FALLBACKS = []
    held = SessionStore(first.session_key)
    assert held["pending"] == "a step"
    assert get_session_user(held) is not None


def test_a_first_request_finds_the_row_it_would_hold_gone(settings):
    first, second = _read_after_a_new_secret_key(settings)
    SessionStore().delete(first.session_key)

    with transaction.atomic():
        assert second.hold_row() is False

    assert second["pending"] == "a step"
    assert second.modified is False, "nothing left to save"
