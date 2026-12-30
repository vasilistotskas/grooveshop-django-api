"""Tests for the Channels WebSocket auth middleware.

The ``access_token`` / ``authenticate_token`` / ``_renew_token`` /
``_cleanup_token`` path was removed in favour of the ticket-only flow.
These tests cover:
- ``authenticate_ticket``: the ticket helper's answer, the live check of the
  login the ticket names, user active/inactive, empty/missing ticket.
- ``TokenAuthMiddleware.__call__``: ticket path, no-ticket → AnonymousUser.
- ``TokenAuthMiddlewareStack``.
"""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from allauth.usersessions.models import UserSession
from channels.db import database_sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone
from knox.models import get_token_model

from core.middleware.channels import (
    TokenAuthMiddleware,
    TokenAuthMiddlewareStack,
    authenticate_ticket,
)
from tests.utils.login import signed_in_token
from user.models.login_token import LoginToken

User = get_user_model()
Token = get_token_model()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _spends(login):
    """The ticket helper answering with *login* (``None``: no such
    ticket). ``core.tickets`` has its own tests against real Redis; here the
    middleware is tested on what it does with the answer."""
    return patch("core.middleware.channels.tickets.spend", return_value=login)


# ---------------------------------------------------------------------------
# authenticate_ticket unit tests
# ---------------------------------------------------------------------------


class TestAuthenticateTicketWithoutUser(TransactionTestCase):
    """Paths that return before the user lookup, so run no query.

    ``database_sync_to_async`` still calls ``close_old_connections()``
    on the thread it runs in, which closes a connection held inside a
    test transaction: the same reason as ``TestAuthenticateTicket``
    below, though nothing is written here.
    """

    async def test_empty_string_returns_anonymous(self):
        user, login = await authenticate_ticket("")
        self.assertIsInstance(user, AnonymousUser)
        self.assertIsNone(login)

    async def test_none_ticket_returns_anonymous(self):
        user, login = await authenticate_ticket(None)  # type: ignore[arg-type]
        self.assertIsInstance(user, AnonymousUser)
        self.assertIsNone(login)

    # -- GETDEL returns None (ticket not in cache or already consumed) -------

    async def test_missing_cache_entry_returns_anonymous(self):
        with _spends(None):
            user, login = await authenticate_ticket("abc")
        self.assertIsInstance(user, AnonymousUser)
        self.assertIsNone(login)


class TestAuthenticateTicket(TransactionTestCase):
    """The user lookup runs under ``database_sync_to_async``, whose
    ``close_old_connections()`` closes a connection held inside a test
    transaction, so these rows must be really committed."""

    @database_sync_to_async
    def _create_user(self, *, active=True):
        user = User.objects.create_user(
            username="ws_test",
            email="ws@example.com",
            password="hunter2",
        )
        if not active:
            user.is_active = False
            user.save(update_fields=["is_active"])
        return user

    @database_sync_to_async
    def _create_token(self, user):
        token_obj, _ = signed_in_token(user)
        return token_obj

    # -- inactive user -------------------------------------------------------

    async def test_inactive_user_returns_anonymous(self):
        user = await self._create_user(active=False)
        token = await self._create_token(user)

        with _spends(token.digest):
            found, login = await authenticate_ticket("abc")
        self.assertIsInstance(found, AnonymousUser)
        self.assertIsNone(login)

    # -- the login is gone or over -------------------------------------------

    async def test_a_revoked_login_is_refused_while_another_goes_on(self):
        user = await self._create_user()
        revoked = await self._create_token(user)
        await self._create_token(user)
        # Deleting the row through the instance would clear its digest, the
        # primary key.
        await Token.objects.filter(pk=revoked.pk).adelete()

        with _spends(revoked.digest):
            found, login = await authenticate_ticket("abc")

        self.assertIsInstance(found, AnonymousUser)
        self.assertIsNone(login)

    async def test_an_expired_login_is_refused(self):
        user = await self._create_user()
        token = await self._create_token(user)
        token.expiry = timezone.now() - timedelta(seconds=1)
        await token.asave(update_fields=["expiry"])

        with _spends(token.digest):
            found, login = await authenticate_ticket("abc")

        self.assertIsInstance(found, AnonymousUser)
        self.assertIsNone(login)

    # -- happy path: GETDEL on the prefixed key returns the user -------------

    async def test_valid_ticket_returns_user_and_its_login(self):
        user = await self._create_user()
        token = await self._create_token(user)

        with _spends(token.digest) as spend:
            found, login = await authenticate_ticket("myticket")

        self.assertEqual(found.pk, user.pk)
        link = await LoginToken.objects.aget(digest=token.digest)
        row = await UserSession.objects.aget(session_key=link.session_key)
        self.assertEqual(login, row.pk)
        spend.assert_called_once_with("ws", "myticket")


# ---------------------------------------------------------------------------
# TokenAuthMiddleware.__call__
# ---------------------------------------------------------------------------


class TestTokenAuthMiddleware(SimpleTestCase):
    async def _middleware(self):
        async def inner(scope, receive, send):
            pass

        return TokenAuthMiddleware(inner)

    async def test_ticket_param_calls_authenticate_ticket(self):
        middleware = await self._middleware()
        scope = {"query_string": b"ticket=myticket", "user": None}

        mock_user = MagicMock()
        mock_user.is_anonymous = False

        with patch(
            "core.middleware.channels.authenticate_ticket",
            AsyncMock(return_value=(mock_user, 7)),
        ) as mock_auth:
            await middleware(scope, AsyncMock(), AsyncMock())

        # The tenant is passed so the lookup runs in the connecting
        # tenant's schema — the ticket cache key and the knox token
        # table are both schema-scoped, and database_sync_to_async
        # would otherwise run on a thread bound to whatever schema the
        # previous request left behind.
        mock_auth.assert_called_once_with("myticket", scope.get("tenant"))
        self.assertEqual(scope["user"], mock_user)
        self.assertEqual(scope["login"], 7)

    async def test_no_ticket_produces_anonymous(self):
        middleware = await self._middleware()
        scope = {"query_string": b"other=value", "user": None}

        await middleware(scope, AsyncMock(), AsyncMock())

        self.assertIsInstance(scope["user"], AnonymousUser)
        self.assertIsNone(scope["login"])

    async def test_access_token_param_is_ignored(self):
        """The legacy access_token query param is no longer accepted."""
        middleware = await self._middleware()
        scope = {"query_string": b"access_token=legacytoken", "user": None}

        await middleware(scope, AsyncMock(), AsyncMock())

        self.assertIsInstance(scope["user"], AnonymousUser)

    async def test_empty_query_string_produces_anonymous(self):
        middleware = await self._middleware()
        scope = {"user": None}

        await middleware(scope, AsyncMock(), AsyncMock())

        self.assertIsInstance(scope["user"], AnonymousUser)

    def test_token_auth_middleware_stack(self):
        mock_inner = MagicMock()
        result = TokenAuthMiddlewareStack(mock_inner)

        self.assertIsInstance(result, TokenAuthMiddleware)
        self.assertEqual(result.inner, mock_inner)
