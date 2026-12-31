"""What names a staff member's session by its key follows the session to a new
one (``core.session_store.session_key_changed``)."""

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

from core.session_store import SessionStore, session_key_changed
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.models import PlatformStaffToken
from tests.utils.login import stored_session
from user.factories.account import UserAccountFactory

#: Fields that hold a session's key and stay as they are, with the reason.
STAY = {
    "sessions.Session.session_key": "the session itself",
    "search.SearchQuery.session_key": "a visit in the search statistics",
    "recommendation.RecommendationEvent.session_key": (
        "a visit in the recommendation statistics"
    ),
    "user.LoginToken.session_key": "a customer's, which gets no new key",
    "notification.PushSubscription.session_key": (
        "a customer's, which gets no new key"
    ),
}
#: Those that follow a staff member's session: each has a receiver, and a test
#: here.
FOLLOW = {
    "usersessions.UserSession.session_key",
    "tenant.PlatformStaffToken.session_key",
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


def _staff_session() -> tuple[
    SessionStore, list[PlatformStaffToken | UserSession]
]:
    """A staff member's session, and what names it."""
    staff = UserAccountFactory()
    session = stored_session(staff, PLATFORM_STAFF_BACKEND_PATH)
    editor, _ = PlatformStaffToken.objects.create(
        staff, session_key=session.session_key
    )
    listed = UserSession.objects.create(
        user=staff,
        session_key=session.session_key,
        ip="203.0.113.7",
        user_agent="ua",
    )
    return session, [editor, listed]


@pytest.mark.django_db
@pytest.mark.parametrize("former_keys", [[], ["a-former-secret-key"]])
def test_they_follow_a_staff_members_session(settings, former_keys):
    """Also while a former secret key is accepted: the session keeps its key
    only when it was checked against that one."""
    settings.SECRET_KEY_FALLBACKS = former_keys
    session, rows = _staff_session()
    former, person = session.session_key, session[SESSION_KEY]

    session.cycle_key()

    assert session.session_key != former
    for row in rows:
        row.refresh_from_db()
        assert row.session_key == session.session_key
    # Whoever looks finds it signed in, before the request that did this ends.
    stored = Session.objects.get(session_key=session.session_key)
    assert stored.get_decoded()[SESSION_KEY] == person


@pytest.mark.django_db(transaction=True)
def test_the_new_key_and_what_names_it_are_committed_together():
    """A receiver that fails leaves the session as it was."""
    session, rows = _staff_session()
    former = session.session_key

    def fails(**kwargs):
        raise RuntimeError

    session_key_changed.connect(fails)
    try:
        with pytest.raises(RuntimeError):
            session.cycle_key()
    finally:
        session_key_changed.disconnect(fails)

    assert [row.session_key for row in Session.objects.all()] == [former]
    for row in rows:
        row.refresh_from_db()
        assert row.session_key == former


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
