"""What names a session by its key follows the session to a new one
(``core.session_store.session_key_changed``)."""

from __future__ import annotations

import runpy

import psycopg
import pytest
from allauth.usersessions.models import UserSession
from django.apps import apps
from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.models import Session
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError
from django.db.models import Model

from core.api.tokens import is_auth_token_live
from core.session_store import SessionStore, session_key_changed
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.models import PlatformStaffToken
from tests.utils.login import signed_in_token, stored_session
from user.factories.account import UserAccountFactory
from user.models.login_token import LoginToken

#: Fields that hold a session's key and stay as they are, with the reason.
STAY = {
    "sessions.Session.session_key": "the session itself",
    "search.SearchQuery.session_key": "a visit in the search statistics",
    "recommendation.RecommendationEvent.session_key": (
        "a visit in the recommendation statistics"
    ),
}
#: Those that follow it: each has a receiver, and a test here or beside it.
FOLLOW = {
    "user.LoginToken.session_key",
    "usersessions.UserSession.session_key",
    "tenant.PlatformStaffToken.session_key",
    # In a store's schema only: ``tests_mt/test_web_push_logins.py``.
    "notification.PushSubscription.session_key",
}


def test_every_field_that_holds_a_session_key_is_decided():
    fields = {
        f"{model._meta.label}.{field.name}"
        for model in apps.get_models()
        for field in model._meta.concrete_fields
        if "session_key" in field.name
    }

    assert fields == FOLLOW | STAY.keys(), (
        "Connect a receiver of core.session_store.session_key_changed that "
        "moves the field, or say in STAY why it stays."
    )


@pytest.mark.django_db
@pytest.mark.parametrize("staff", [False, True])
def test_they_follow_a_signed_in_session(staff):
    user = UserAccountFactory()
    if staff:
        session = stored_session(user, PLATFORM_STAFF_BACKEND_PATH)
        token, _ = PlatformStaffToken.objects.create(
            user, session_key=session.session_key
        )
        rows: list[Model] = [token]
    else:
        token, _ = signed_in_token(user)
        link = LoginToken.objects.get(digest=token.pk)
        session = SessionStore(link.session_key)
        rows = [link]
    former = session.session_key
    UserSession.objects.filter(session_key=former).delete()
    row = UserSession.objects.create(
        user=user, session_key=former, ip="203.0.113.7", user_agent="ua"
    )

    session.cycle_key()

    row.refresh_from_db()
    assert session.session_key != former
    assert row.session_key == session.session_key
    model = type(rows[0])
    assert list(
        model._default_manager.values_list("session_key", flat=True)
    ) == [session.session_key]
    # Whoever looks finds it signed in, before the request that did this ends.
    stored = Session.objects.get(session_key=session.session_key)
    assert stored.get_decoded()[SESSION_KEY] == str(user.pk)


@pytest.mark.django_db(transaction=True)
def test_the_new_key_and_what_names_it_are_committed_together():
    """A receiver that fails leaves the session as it was."""
    token, _ = signed_in_token(UserAccountFactory())
    [former] = LoginToken.objects.values_list("session_key", flat=True)

    def fails(**kwargs):
        raise RuntimeError

    session_key_changed.connect(fails)
    try:
        with pytest.raises(RuntimeError):
            SessionStore(former).cycle_key()
    finally:
        session_key_changed.disconnect(fails)

    assert list(Session.objects.values_list("session_key", flat=True)) == [
        former
    ]
    assert is_auth_token_live(token.user_id, token.digest) is True


@pytest.mark.django_db
def test_a_fault_of_the_database_is_not_a_session_that_is_gone(monkeypatch):
    """Django makes ``UpdateError`` of both."""
    session = stored_session(UserAccountFactory())

    driver = psycopg.OperationalError("the server closed the connection")

    def away(*args, **kwargs):
        raise OperationalError("away") from driver

    session["later"] = True
    with monkeypatch.context() as patched:
        patched.setattr(Session, "save", away)
        with pytest.raises(OperationalError, match="away") as raised:
            session.save()
    assert raised.value.__cause__ is driver, "for the log"

    session.save()
    assert SessionStore(session.session_key)["later"] is True


def test_the_look_at_a_ping_is_more_often_than_the_pings(monkeypatch):
    path = str(settings.SRC_DIR / "settings" / "websocket.py")
    assert (
        settings.NOTIFICATION_LOGIN_LOOK_SECONDS
        < settings.NOTIFICATION_PING_SECONDS
    )

    monkeypatch.setenv("NOTIFICATION_LOGIN_LOOK_SECONDS", "30")
    with pytest.raises(ImproperlyConfigured, match="two pings"):
        runpy.run_path(path)
