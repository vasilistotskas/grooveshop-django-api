import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import OperationalError
from django.test import SimpleTestCase
from uvicorn.protocols.utils import ClientDisconnected

from notification.consumers import (
    HEARTBEAT_PING,
    HEARTBEAT_PONG,
    NotificationConsumer,
)

User = get_user_model()


@pytest.fixture(autouse=True)
def login_goes_on():
    """The look at the database, answered here: the login goes on."""
    with patch(
        "notification.consumers.channels.login_goes_on",
        AsyncMock(return_value=True),
    ) as look:
        yield look


# The consumer only reads attributes off the scope's user, so unsaved
# instances are enough — no row, no database.
def _user(**kwargs):
    return User(id=42, username="testuser", email="test@test.com", **kwargs)


class TestNotificationConsumer(SimpleTestCase):
    async def test_consumer_directly(self):
        user = _user()

        consumer = NotificationConsumer()
        consumer.scope = {"user": user, "login": "its-session"}
        consumer.channel_layer = MagicMock()
        consumer.channel_layer.group_add = AsyncMock()
        consumer.channel_layer.group_discard = AsyncMock()
        consumer.channel_name = "test_channel"
        consumer.accept = AsyncMock()
        consumer.send = AsyncMock()
        consumer.close = AsyncMock()

        await consumer.connect()

        consumer.channel_layer.group_add.assert_called_with(
            f"tenant_public_user_{user.id}", consumer.channel_name
        )

        consumer.accept.assert_called_once()

        # receive is a no-op (server-push only) — messages are discarded
        test_message = {"text": "Hello, world!"}
        await consumer.receive(text_data=json.dumps(test_message))
        consumer.send.assert_not_called()

        await consumer.receive(text_data="not json")
        consumer.send.assert_not_called()

        await consumer.disconnect(1000)

        consumer.channel_layer.group_discard.assert_any_call(
            f"tenant_public_user_{user.id}", consumer.channel_name
        )

    async def test_is_staff_flag_joins_only_the_user_group(self):
        """WebSocket identities are tenant-schema customers; ``is_staff``
        on that row is residue and must not open any store-wide group."""
        staff_user = _user(is_staff=True)

        consumer = NotificationConsumer()
        consumer.scope = {"user": staff_user, "login": "its-session"}
        consumer.channel_layer = MagicMock()
        consumer.channel_layer.group_add = AsyncMock()
        consumer.channel_layer.group_discard = AsyncMock()
        consumer.channel_name = "test_channel"
        consumer.accept = AsyncMock()
        consumer.close = AsyncMock()

        await consumer.connect()

        consumer.channel_layer.group_add.assert_called_once_with(
            f"tenant_public_user_{staff_user.id}", consumer.channel_name
        )

        await consumer.disconnect(1000)

        consumer.channel_layer.group_discard.assert_called_once_with(
            f"tenant_public_user_{staff_user.id}", consumer.channel_name
        )

    @patch("notification.consumers.logger")
    async def test_connect_with_logging_authenticated_user(self, mock_logger):
        user = _user()

        consumer = NotificationConsumer()
        consumer.scope = {"user": user, "login": "its-session"}
        consumer.channel_layer = MagicMock()
        consumer.channel_layer.group_add = AsyncMock()
        consumer.channel_name = "test_channel"
        consumer.accept = AsyncMock()

        await consumer.connect()

        mock_logger.debug.assert_any_call("NotificationConsumer connect called")
        mock_logger.debug.assert_any_call(f"User from scope: {user.username}")
        mock_logger.debug.assert_any_call(
            f"Authenticated user: {user.username} (ID: {user.id})"
        )
        mock_logger.debug.assert_any_call(
            f"Adding user to group: tenant_public_user_{user.id}"
        )
        mock_logger.debug.assert_any_call("Accepting connection")
        mock_logger.debug.assert_any_call("Connection accepted")

        self.assertEqual(consumer.user, user)
        self.assertEqual(consumer.group_name, f"tenant_public_user_{user.id}")

    @patch("notification.consumers.logger")
    async def test_connect_with_logging_anonymous_user(self, mock_logger):
        anonymous_user = AnonymousUser()

        consumer = NotificationConsumer()
        consumer.scope = {"user": anonymous_user}
        # connect() now calls accept() BEFORE close(code=4003) on anonymous
        # users — Channels protocol requires the handshake to complete
        # before application close codes are delivered. Mock both.
        consumer.accept = AsyncMock()
        consumer.close = AsyncMock()

        await consumer.connect()

        mock_logger.debug.assert_any_call("NotificationConsumer connect called")
        mock_logger.debug.assert_any_call("User from scope: AnonymousUser")
        mock_logger.warning.assert_called_with(
            "Anonymous user, closing connection"
        )

        consumer.close.assert_called_with(code=4003)

    @patch("notification.consumers.logger")
    async def test_connect_keyerror_handling(self, mock_logger):
        consumer = NotificationConsumer()
        consumer.scope = {}
        consumer.close = AsyncMock()

        await consumer.connect()

        mock_logger.error.assert_called()
        consumer.close.assert_called_with(code=4000)

    @patch("notification.consumers.logger")
    async def test_connect_exception_handling(self, mock_logger):
        consumer = NotificationConsumer()
        consumer.scope = {"user": "invalid_user_object"}
        consumer.close = AsyncMock()

        await consumer.connect()

        mock_logger.exception.assert_called()
        consumer.close.assert_called_with(code=4500)

    @patch("notification.consumers.logger")
    async def test_disconnect_with_logging_no_user(self, mock_logger):
        consumer = NotificationConsumer()
        consumer.user = None

        await consumer.disconnect(1000)

        mock_logger.debug.assert_any_call(
            "NotificationConsumer disconnect called with code: 1000"
        )
        mock_logger.debug.assert_any_call("No user in disconnect")

    @patch("notification.consumers.logger")
    async def test_disconnect_with_logging_authenticated_user(
        self, mock_logger
    ):
        user = _user()

        consumer = NotificationConsumer()
        consumer.user = user
        consumer.group_name = f"tenant_public_user_{user.id}"
        consumer.channel_layer = MagicMock()
        consumer.channel_layer.group_discard = AsyncMock()
        consumer.channel_name = "test_channel"

        await consumer.disconnect(1000)

        mock_logger.debug.assert_any_call(
            "NotificationConsumer disconnect called with code: 1000"
        )
        mock_logger.debug.assert_any_call(
            f"Removing user from group: tenant_public_user_{user.id}"
        )

        consumer.channel_layer.group_discard.assert_called_with(
            f"tenant_public_user_{user.id}", "test_channel"
        )

    @patch("notification.consumers.logger")
    async def test_disconnect_with_anonymous_user(self, mock_logger):
        consumer = NotificationConsumer()
        consumer.user = AnonymousUser()

        await consumer.disconnect(1000)

        mock_logger.debug.assert_any_call(
            "NotificationConsumer disconnect called with code: 1000"
        )

    @patch("notification.consumers.logger")
    async def test_send_notification_with_logging(self, mock_logger):
        consumer = await _connected()
        consumer.send = AsyncMock()

        event = {"type": "test", "message": "Test notification"}
        await consumer.send_notification(event)

        mock_logger.debug.assert_called_with(f"Sending notification: {event}")
        consumer.send.assert_called_with(text_data=json.dumps(event))

    async def test_receive_answers_the_heartbeat_ping_with_pong(self):
        """The storefront closes a socket that does not answer its ping
        within 5 seconds, so the answer is what keeps the socket open."""
        consumer = await _connected()
        consumer.send = AsyncMock()

        await consumer.receive(text_data="ping")

        consumer.send.assert_awaited_once_with(text_data="pong")

    @patch("notification.consumers.logger")
    async def test_receive_discards_message_and_logs(self, mock_logger):
        consumer = NotificationConsumer()
        consumer.send = AsyncMock()

        await consumer.receive(text_data=json.dumps({"message": "test"}))

        mock_logger.debug.assert_called_with(
            "Client message received and discarded (server-push only)"
        )
        consumer.send.assert_not_called()


async def _connected(**scope):
    consumer = NotificationConsumer()
    consumer.scope = {"user": _user(), "login": "its-session", **scope}
    consumer.channel_layer = MagicMock()
    consumer.channel_layer.group_add = AsyncMock()
    consumer.channel_layer.group_discard = AsyncMock()
    consumer.channel_name = "test_channel"
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    await consumer.connect()
    return consumer


class TestASocketClosesWithItsLogin(SimpleTestCase):
    """It looks when it has joined its group, when it is told that a login of
    the customer ended, and at each heartbeat."""

    @pytest.fixture(autouse=True)
    def _login(self, login_goes_on, settings):
        self.login_goes_on = login_goes_on
        self.settings_ = settings
        settings.NOTIFICATION_LOGIN_LOOK_SECONDS = 0

    async def test_it_looks_at_its_own_login_in_its_own_store(self):
        tenant = SimpleNamespace(schema_name="a_store")

        await _connected(tenant=tenant)

        self.login_goes_on.assert_awaited_once_with("its-session", tenant)

    async def test_a_login_that_ended_before_it_joined_closes_it(self):
        self.login_goes_on.return_value = False

        consumer = await _connected()

        consumer.accept.assert_awaited_once_with()
        consumer.close.assert_awaited_once_with(code=4003)

    async def test_told_of_an_ending_it_closes_only_with_its_own_login(self):
        consumer = await _connected()

        await consumer.force_logout({"type": "force.logout", "revoked_at": 0})
        consumer.close.assert_not_called()

        self.login_goes_on.return_value = False
        await consumer.force_logout({"type": "force.logout", "revoked_at": 0})
        consumer.close.assert_awaited_once_with(code=4003)

    async def test_a_heartbeat_of_an_ended_login_is_not_answered(self):
        consumer = await _connected()
        consumer.send = AsyncMock()

        await consumer.receive(text_data=HEARTBEAT_PING)
        consumer.send.assert_awaited_once_with(text_data=HEARTBEAT_PONG)
        consumer.close.assert_not_called()

        self.login_goes_on.return_value = False
        await consumer.receive(text_data=HEARTBEAT_PING)
        consumer.send.assert_awaited_once()
        consumer.close.assert_awaited_once_with(code=4003)

    async def test_pings_inside_the_period_are_answered_without_a_look(self):
        self.settings_.NOTIFICATION_LOGIN_LOOK_SECONDS = 20
        consumer = await _connected()
        consumer.send = AsyncMock()
        self.login_goes_on.return_value = False

        for _ in range(3):
            await consumer.receive(text_data=HEARTBEAT_PING)

        assert consumer.send.await_count == 3
        self.login_goes_on.assert_awaited_once()

        consumer.looked_at -= 20
        await consumer.receive(text_data=HEARTBEAT_PING)
        consumer.close.assert_awaited_once_with(code=4003)

    async def test_a_message_is_not_passed_on_to_an_ended_login(self):
        consumer = await _connected()
        consumer.send = AsyncMock()
        await consumer.send_notification({"message": "first"})
        consumer.send.assert_awaited_once()

        self.login_goes_on.return_value = False
        for _ in range(2):
            await consumer.send_notification({"message": "later"})

        consumer.send.assert_awaited_once()
        consumer.close.assert_awaited_once_with(code=4003)
        consumer.channel_layer.group_discard.assert_awaited_once()
        assert self.login_goes_on.await_count == 3, "closed once, for good"

    async def test_messages_and_pings_share_one_look_in_a_period(self):
        self.settings_.NOTIFICATION_LOGIN_LOOK_SECONDS = 20
        consumer = await _connected()
        consumer.send = AsyncMock()

        await consumer.send_notification({"message": "at once"})
        self.login_goes_on.assert_awaited_once()
        consumer.looked_at -= 20
        await consumer.send_notification({"message": "due"})
        await consumer.receive(text_data=HEARTBEAT_PING)

        assert consumer.send.await_count == 3
        assert self.login_goes_on.await_count == 2

    @patch("notification.consumers.logger")
    async def test_a_look_that_fails_keeps_the_socket_and_is_logged_once(
        self, logger
    ):
        self.login_goes_on.side_effect = OperationalError("away")
        consumer = await _connected()
        consumer.send = AsyncMock()

        await consumer.receive(text_data=HEARTBEAT_PING)
        await consumer.receive(text_data=HEARTBEAT_PING)
        await consumer.force_logout({"type": "force.logout", "revoked_at": 0})
        await consumer.send_notification({})

        consumer.close.assert_not_called()
        assert consumer.send.await_args_list == [
            call(text_data=HEARTBEAT_PONG),
            call(text_data=HEARTBEAT_PONG),
            call(text_data="{}"),
        ]
        logger.exception.assert_called_once()

        self.login_goes_on.side_effect = None
        self.login_goes_on.return_value = False
        await consumer.receive(text_data=HEARTBEAT_PING)
        consumer.close.assert_awaited_once_with(code=4003)

    async def test_a_socket_of_no_login_closes(self):
        consumer = await _connected(login=None)

        consumer.close.assert_awaited_once_with(code=4003)


class TestHandshakeClientDisconnect(SimpleTestCase):
    """django#1116: a visitor leaving while ws/notifications/ is accepting
    the socket raises ClientDisconnected from uvicorn. It must not log an
    error or try to close the gone socket, must leave the channel group it
    already joined, and must re-raise ClientDisconnected so uvicorn closes
    the transport quietly."""

    @patch("notification.consumers.logger")
    async def test_authenticated_disconnect_during_accept_leaves_group_quietly(
        self, mock_logger
    ):
        user = _user()
        consumer = NotificationConsumer()
        consumer.scope = {"user": user, "login": "its-session"}
        consumer.channel_layer = MagicMock()
        consumer.channel_layer.group_add = AsyncMock()
        consumer.channel_layer.group_discard = AsyncMock()
        consumer.channel_name = "test_channel"
        consumer.accept = AsyncMock(side_effect=ClientDisconnected())
        consumer.close = AsyncMock()

        with self.assertRaises(ClientDisconnected):
            await consumer.connect()

        consumer.channel_layer.group_discard.assert_awaited_once_with(
            f"tenant_public_user_{user.id}", "test_channel"
        )
        self.assertIsNone(consumer.group_name)
        consumer.close.assert_not_called()
        mock_logger.error.assert_not_called()
        mock_logger.exception.assert_not_called()

    @patch("notification.consumers.logger")
    async def test_anonymous_disconnect_during_accept_is_quiet(
        self, mock_logger
    ):
        consumer = NotificationConsumer()
        consumer.scope = {"user": AnonymousUser()}
        consumer.accept = AsyncMock(side_effect=ClientDisconnected())
        consumer.close = AsyncMock()

        with self.assertRaises(ClientDisconnected):
            await consumer.connect()

        consumer.close.assert_not_called()
        mock_logger.error.assert_not_called()
        mock_logger.exception.assert_not_called()

    @patch("notification.consumers.logger")
    async def test_anonymous_disconnect_during_close_is_quiet(
        self, mock_logger
    ):
        consumer = NotificationConsumer()
        consumer.scope = {"user": AnonymousUser()}
        consumer.accept = AsyncMock()
        consumer.close = AsyncMock(side_effect=ClientDisconnected())

        with self.assertRaises(ClientDisconnected):
            await consumer.connect()

        consumer.close.assert_awaited_once_with(code=4003)
        mock_logger.error.assert_not_called()
        mock_logger.exception.assert_not_called()

    @patch("notification.consumers.logger")
    async def test_redis_oserror_in_group_add_is_still_logged_as_error(
        self, mock_logger
    ):
        """A channel-layer OSError (Redis down) is not a client disconnect."""
        consumer = NotificationConsumer()
        consumer.scope = {"user": _user()}
        consumer.channel_layer = MagicMock()
        consumer.channel_layer.group_add = AsyncMock(
            side_effect=ConnectionRefusedError("redis down")
        )
        consumer.channel_layer.group_discard = AsyncMock()
        consumer.channel_name = "test_channel"
        consumer.accept = AsyncMock()
        consumer.close = AsyncMock()

        await consumer.connect()

        mock_logger.exception.assert_called_once_with(
            "Unexpected error in connect"
        )
        # The join may have been half done, so it is undone.
        consumer.channel_layer.group_discard.assert_awaited_once()
        consumer.close.assert_awaited_once_with(code=4500)

    @patch("notification.consumers.logger")
    async def test_a_client_gone_while_an_error_closes_the_socket_leaves_group(
        self, mock_logger
    ):
        """Accepting fails with another error and the client is gone too, so
        the close raises: the group must have been left by then."""
        for error, code in ((KeyError("x"), 4000), (OSError("boom"), 4500)):
            with self.subTest(code=code):
                user = _user()
                consumer = NotificationConsumer()
                consumer.scope = {"user": user, "login": "its-session"}
                consumer.channel_layer = MagicMock()
                consumer.channel_layer.group_add = AsyncMock()
                consumer.channel_layer.group_discard = AsyncMock()
                consumer.channel_name = "test_channel"
                consumer.accept = AsyncMock(side_effect=error)
                consumer.close = AsyncMock(side_effect=ClientDisconnected())

                with self.assertRaises(ClientDisconnected):
                    await consumer.connect()

                consumer.close.assert_awaited_once_with(code=code)
                consumer.channel_layer.group_discard.assert_awaited_once_with(
                    f"tenant_public_user_{user.id}", "test_channel"
                )
                self.assertIsNone(consumer.group_name)
