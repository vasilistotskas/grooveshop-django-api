"""``ws/notifications/`` through the real ASGI stack: its refusals, and the
heartbeat a signed-in socket is answered.

``asgi.application`` wraps the consumer in the origin validator, the
tenant gate and the ticket auth, so these connect exactly as a browser
does rather than calling one layer in isolation.

The tests drive the application with ``asgiref``'s
``ApplicationCommunicator`` and the raw ASGI websocket events. Channels'
``WebsocketCommunicator`` is a thin wrapper over it, but importing
``channels.testing`` pulls in ``daphne.testing``, and daphne (with
Twisted) is not a dependency of this project.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

from asgiref.testing import ApplicationCommunicator
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from django.contrib.sessions.models import Session
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from django_tenants.utils import tenant_context
from knox.models import AuthToken

from asgi import application
from core import tickets
from core.session_store import SessionStore
from notification.groups import send_to_user_group
from tenant.models import TenantDomain
from tests.utils.login import signed_in_token
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory
from user.models.login_token import LoginToken
from user.services import logins
from user.tasks import push_force_logout

HOST = b"shop.example"
ORIGIN = b"https://shop.example"
CLOSED = {"type": "websocket.close", "code": 4003}
PONG = {"type": "websocket.send", "text": "pong"}


def _communicator(
    host: bytes, query_string: bytes = b""
) -> ApplicationCommunicator:
    return ApplicationCommunicator(
        application,
        {
            "type": "websocket",
            "path": "/ws/notifications/",
            "query_string": query_string,
            "headers": [(b"host", host), (b"origin", ORIGIN)],
            "subprotocols": [],
        },
    )


async def _connect(
    communicator: ApplicationCommunicator,
) -> tuple[bool, dict[str, Any]]:
    """Send ``websocket.connect`` and report whether the handshake was
    accepted, with the first event the application answered."""
    await communicator.send_input({"type": "websocket.connect"})
    event = await communicator.receive_output(timeout=1)
    return event["type"] == "websocket.accept", event


class WebsocketStackRefusalTestCase(TransactionTestCase):
    """The tenant lookup runs under ``database_sync_to_async``, so the
    domain row must be really committed."""

    @database_sync_to_async
    def _store(self):
        TenantDomain.objects.create(
            tenant=store_tenant("ws_stack"), domain="shop.example"
        )

    async def test_no_ticket_is_accepted_then_closed_as_unauthenticated(
        self,
    ):
        """The consumer completes the handshake so the application close
        code reaches the client, then closes with 4003."""
        await self._store()
        communicator = _communicator(HOST)

        connected, _ = await _connect(communicator)

        assert connected is True
        assert await communicator.receive_output(timeout=1) == {
            "type": "websocket.close",
            "code": 4003,
        }

    async def test_unknown_host_is_refused_before_the_handshake(self):
        communicator = _communicator(b"other.example")

        connected, event = await _connect(communicator)

        assert connected is False
        assert event["type"] == "websocket.close"
        assert event["code"] == 4004


@override_settings(NOTIFICATION_LOGIN_LOOK_SECONDS=0)
class WebsocketStackHeartbeatTestCase(TransactionTestCase):
    """A signed-in socket, connected the way the storefront connects: a
    ticket minted for the store, spent by the ticket auth, then the
    consumer. The storefront pings every 30 seconds and closes a socket
    that does not answer within 5."""

    @database_sync_to_async
    def _signed_in_ticket(self) -> str:
        self.tenant = store_tenant("ws_heartbeat")
        TenantDomain.objects.create(tenant=self.tenant, domain="shop.example")
        with tenant_context(self.tenant):
            self.user = UserAccountFactory()
            return self._ticket()

    def _ticket(self) -> str:
        login, _ = signed_in_token(self.user)
        return tickets.mint(tickets.WEBSOCKET, login.digest, 60)

    @database_sync_to_async
    def _another_ticket(self) -> str:
        with tenant_context(self.tenant):
            return self._ticket()

    @database_sync_to_async
    def _end_first_login(self, *, telling: bool) -> None:
        with tenant_context(self.tenant):
            first = AuthToken.objects.earliest("created")
            session_key = LoginToken.objects.get(digest=first.pk).session_key
            if telling:
                logins.clear_up([session_key])
            Session.objects.filter(session_key=session_key).delete()

    @database_sync_to_async
    def _push(self, args) -> None:
        with tenant_context(self.tenant):
            push_force_logout.run(*args)

    async def _open(self, ticket: str) -> ApplicationCommunicator:
        communicator = _communicator(HOST, f"ticket={ticket}".encode())
        connected, _ = await _connect(communicator)
        assert connected is True
        return communicator

    async def _ping(self, communicator: ApplicationCommunicator) -> dict:
        await communicator.send_input(
            {"type": "websocket.receive", "text": "ping"}
        )
        return await communicator.receive_output(timeout=1)

    async def _hang_up(self, communicator: ApplicationCommunicator) -> None:
        await communicator.send_input(
            {"type": "websocket.disconnect", "code": 1000}
        )
        await communicator.wait(timeout=1)

    async def test_a_login_that_ended_untold_closes_its_socket_at_the_ping(
        self,
    ):
        ended = await self._open(await self._signed_in_ticket())
        other = await self._open(await self._another_ticket())

        await self._end_first_login(telling=False)

        assert await self._ping(ended) == CLOSED
        assert await self._ping(other) == PONG
        await self._hang_up(ended)
        await self._hang_up(other)

    @database_sync_to_async
    def _notify(self) -> None:
        with tenant_context(self.tenant):
            send_to_user_group(
                get_channel_layer(),
                self.user.pk,
                {"type": "send_notification", "message": "for the customer"},
            )

    async def test_a_silent_socket_gets_no_message_after_an_untold_ending(self):
        ended = await self._open(await self._signed_in_ticket())
        other = await self._open(await self._another_ticket())

        await self._end_first_login(telling=False)
        await self._notify()

        assert await ended.receive_output(timeout=1) == CLOSED
        message = await other.receive_output(timeout=1)
        assert "for the customer" in message["text"]
        await self._notify()
        assert await ended.receive_nothing(timeout=0.3) is True
        await self._hang_up(ended)
        await self._hang_up(other)

    @database_sync_to_async
    def _change(self, what: str) -> None:
        with tenant_context(self.tenant):
            match what:
                case "its token was taken":
                    AuthToken.objects.all().delete()
                case "its token ran out":
                    AuthToken.objects.update(
                        expiry=timezone.now() - timedelta(minutes=1)
                    )
                case "its session has a new key":
                    former = LoginToken.objects.get().session_key
                    SessionStore(former).cycle_key()
                    assert LoginToken.objects.get().session_key != former
                case _:
                    raise ValueError(what)

    async def test_a_login_that_goes_on_keeps_its_socket(self):
        """The socket belongs to the session, not to its token or its key."""
        socket = await self._open(await self._signed_in_ticket())

        for what in (
            "its session has a new key",
            "its token ran out",
            "its token was taken",
        ):
            await self._change(what)
            assert await self._ping(socket) == PONG, what
            await self._notify()
            message = await socket.receive_output(timeout=1)
            assert "for the customer" in message["text"], what

        await self._hang_up(socket)

    async def test_an_ending_that_is_told_closes_its_socket_at_once(self):
        """Through the task and the channel layer, with the message sockets of
        the release before know too."""
        ended = await self._open(await self._signed_in_ticket())
        other = await self._open(await self._another_ticket())

        with patch("user.tasks.push_force_logout.apply_async") as push:
            await self._end_first_login(telling=True)
        await self._push(push.call_args.kwargs["args"])

        assert await ended.receive_output(timeout=1) == CLOSED
        assert await other.receive_nothing(timeout=0.3) is True
        assert await self._ping(other) == PONG
        await self._hang_up(ended)
        await self._hang_up(other)

    async def test_a_ping_is_answered_with_pong_and_nothing_else_is(self):
        ticket = await self._signed_in_ticket()
        communicator = _communicator(HOST, f"ticket={ticket}".encode())

        connected, _ = await _connect(communicator)
        assert connected is True

        await communicator.send_input(
            {"type": "websocket.receive", "text": "ping"}
        )
        assert await communicator.receive_output(timeout=1) == {
            "type": "websocket.send",
            "text": "pong",
        }

        await communicator.send_input(
            {"type": "websocket.receive", "text": '{"hello": "server"}'}
        )
        assert await communicator.receive_nothing(timeout=0.3) is True

        await communicator.send_input(
            {"type": "websocket.disconnect", "code": 1000}
        )
        await communicator.wait(timeout=1)
