"""A signed-in customer for a test that needs the API token and not the
sign-in itself."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from allauth.usersessions.models import UserSession
from django.conf import settings
from django.contrib.auth import (
    BACKEND_SESSION_KEY,
    HASH_SESSION_KEY,
    SESSION_KEY,
)
from knox.crypto import hash_token
from knox.models import AuthToken

from core.api.tokens import SessionTokenStrategy
from core.session_store import SessionStore


def stored_session(user: Any, backend: str | None = None) -> SessionStore:
    """A session that signs *user* in, as Django's ``login`` leaves it."""
    session = SessionStore()
    session[SESSION_KEY] = str(user.pk)
    session[BACKEND_SESSION_KEY] = (
        backend or settings.AUTHENTICATION_BACKENDS[0]
    )
    session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    session.save()
    return session


def signed_in_token(user: Any) -> tuple[AuthToken, str]:
    """The API token of a new login of *user*, in the schema that is bound,
    and its raw value. ``AuthToken.objects.create`` alone makes a token that
    no login has, which is refused."""
    session = stored_session(user)
    UserSession.objects.create(
        user=user,
        session_key=session.session_key,
        ip="203.0.113.7",
        user_agent="",
    )
    token = SessionTokenStrategy().create_access_token(
        SimpleNamespace(user=user, session=session)
    )
    assert token is not None
    return AuthToken.objects.get(digest=hash_token(token)), token
