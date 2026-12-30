"""``core.session_store``: a session's cache entry never outlives its row.

On the engine production runs; the rest of the suite keeps its sessions in
the database alone (``tests/conftest.py``).
"""

from __future__ import annotations

import secrets
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.sessions.backends.db import SessionStore as DBStore
from django.core import mail
from django.core.cache import cache
from django.db import connection, transaction
from django.test import Client
from django_tenants.utils import schema_context
from rest_framework import status

from core.session_store import SessionStore
from settings.security import SESSION_ENGINE
from tests.utils.concurrency import in_thread
from user.factories.account import UserAccountFactory
from user.services import logins

pytestmark = pytest.mark.django_db(transaction=True)

BASE = "/_allauth/app/v1"
PASSWORD = secrets.token_urlsafe(16)
WAIT = 30


@pytest.fixture(autouse=True)
def _production_engine(settings):
    settings.SESSION_ENGINE = SESSION_ENGINE


def _stored() -> str:
    session = SessionStore()
    session["who"] = "customer"
    session.save()
    assert session.session_key
    return session.session_key


def _entry(key: str) -> str:
    return SessionStore.cache_key_prefix + key


def _ended(key: str) -> bool:
    return cache.get(_entry(key)) is None and not SessionStore().exists(key)


def test_a_stored_session_is_read_from_the_cache_and_back_from_its_row():
    key = _stored()
    with connection.execute_wrapper(_no_query):
        assert SessionStore(key)["who"] == "customer"

    cache.delete(_entry(key))

    assert SessionStore(key)["who"] == "customer"
    assert cache.get(_entry(key)) == {"who": "customer"}


def _no_query(execute, sql, params, many, context):
    raise AssertionError(f"ran a query: {sql}")


def test_an_entry_filled_before_the_commit_goes_at_the_commit():
    """In the schema the session was ended in, wherever the commit is."""
    with schema_context("a_store"):
        key = _stored()

    with transaction.atomic():
        with schema_context("a_store"):
            SessionStore().delete(key)
            cache.set(_entry(key), {"who": "customer"})
        cache.set(_entry(key), "public's own")

    with schema_context("a_store"):
        assert _ended(key)
    assert cache.get(_entry(key)) == "public's own"


def test_a_delete_that_is_rolled_back_ends_nothing():
    key = _stored()

    with transaction.atomic():
        SessionStore().delete(key)
        assert _ended(key), "ended at once for the request that ended it"
        transaction.set_rollback(True)

    assert SessionStore(key)["who"] == "customer"


def test_a_read_that_began_before_the_end_leaves_no_entry():
    key = _stored()
    cache.delete(_entry(key))
    read_row = DBStore._get_session_from_db

    def ended_after_the_read(store):
        row = read_row(store)
        SessionStore().delete(key)
        return row

    reader = SessionStore(key)
    with patch.object(DBStore, "_get_session_from_db", ended_after_the_read):
        assert reader.get("who") is None

    assert reader.session_key is None
    assert _ended(key)


def test_a_save_that_began_before_the_end_leaves_no_entry():
    key = _stored()
    write_row = DBStore.save

    def ended_after_the_write(store, must_create=False):
        write_row(store, must_create)
        SessionStore().delete(key)

    writer = SessionStore(key)
    writer["who"] = "still here"
    with patch.object(DBStore, "save", ended_after_the_write):
        writer.save()

    assert _ended(key)


def _call(method: str, path: str, body=None, session: str | None = None):
    headers = {"HTTP_X_SESSION_TOKEN": session} if session else {}
    return getattr(Client(), method)(
        f"{BASE}{path}",
        data=body,
        content_type="application/json",
        **headers,
    )


def _sign_in(email: str) -> str:
    response = _call(
        "post", "/auth/login", {"email": email, "password": PASSWORD}
    )
    assert response.status_code == status.HTTP_200_OK
    return response.json()["meta"]["session_token"]


def test_a_login_ended_by_an_email_change_stays_ended():
    """A request of the other login, made after its session was ended and
    before the change is committed."""
    account = UserAccountFactory(plain_password=PASSWORD)
    EmailAddress.objects.filter(user=account).delete()
    EmailAddress.objects.create(
        user=account, email=account.email, verified=True, primary=True
    )
    own, other = _sign_in(account.email), _sign_in(account.email)
    mail.outbox.clear()
    added = _call("post", "/account/email", {"email": "new@example.com"}, own)
    assert added.status_code == status.HTTP_200_OK
    code = next(
        part
        for part in mail.outbox[-1].body.split()
        if part.isdigit() and len(part) == 6
    )
    end_other_logins = logins.end_other_logins
    failures: list[BaseException] = []
    requests = []

    def then_the_other_calls(request, user):
        ended = end_other_logins(request, user)
        assert ended["sessions"] == 1
        # It reads its session, then waits for this transaction to record
        # its activity.
        worker = in_thread(
            lambda: _call("get", "/auth/session", session=other), failures
        )
        requests.append(worker)
        assert worker.blocked_within(WAIT), failures
        assert cache.get(_entry(other)), "it read its session"
        return ended

    with patch.object(logins, "end_other_logins", then_the_other_calls):
        confirmed = _call("post", "/auth/email/verify", {"key": code}, own)
    for worker in requests:
        worker.finish(WAIT)

    assert confirmed.status_code == status.HTTP_200_OK
    assert len(requests) == 1
    assert (
        _call("get", "/auth/session", session=other).status_code
        == status.HTTP_410_GONE
    )
    assert (
        _call("get", "/auth/session", session=own).status_code
        == status.HTTP_200_OK
    )


def test_a_held_row_is_read_again_past_the_cache():
    key = _stored()
    session = SessionStore(key)
    assert session["who"] == "customer"
    other = SessionStore(key)
    other["who"] = "changed"
    other.save()
    cache.set(_entry(key), {"who": "customer"})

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


def test_a_key_made_by_this_request_is_held_with_its_data():
    """As when a rotated secret gives the session a new key: its row is
    empty until the session is saved."""
    session = SessionStore(_stored())
    assert session["who"] == "customer"
    session.cycle_key()
    session["who"] = "same person"

    with transaction.atomic():
        assert session.hold_row() is True

    assert session["who"] == "same person"
