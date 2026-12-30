import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase
from uvicorn.protocols.utils import ClientDisconnected

from notification.consumers import NotificationConsumer

User = get_user_model()


# The consumer only reads attributes off the scope's user, so unsaved
# instances are enough — no row, no database.
def _user(**kwargs):
    return User(id=42, username="testuser", email="test@test.com", **kwargs)


class TestNotificationConsumer(SimpleTestCase):
    async def test_consumer_directly(self):
        user = _user()

        consumer = NotificationConsumer()
        consumer.scope = {"user": user}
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
        consumer.scope = {"user": staff_user}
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
        consumer.scope = {"user": user}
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
        consumer = NotificationConsumer()
        consumer.send = AsyncMock()

        event = {"type": "test", "message": "Test notification"}
        await consumer.send_notification(event)

        mock_logger.debug.assert_called_with(f"Sending notification: {event}")
        consumer.send.assert_called_with(text_data=json.dumps(event))

    async def test_receive_answers_the_heartbeat_ping_with_pong(self):
        """The storefront closes a socket that does not answer its ping
        within 5 seconds, so the answer is what keeps the socket open."""
        consumer = NotificationConsumer()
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
    consumer.scope = {"user": _user(), **scope}
    consumer.channel_layer = MagicMock()
    consumer.channel_layer.group_add = AsyncMock()
    consumer.channel_layer.group_discard = AsyncMock()
    consumer.channel_name = "test_channel"
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    await consumer.connect()
    return consumer


class TestForceLogoutKeepsALaterSignIn(SimpleTestCase):
    """The force.logout push follows the change on Celery, so it can arrive
    after the user signed in again. A socket that authenticated after the
    revocation is the new sign-in, not a revoked session."""

    async def test_a_logout_revoked_before_the_socket_signed_in_is_ignored(
        self,
    ):
        consumer = await _connected()

        await consumer.force_logout(
            {"type": "force.logout", "revoked_at": time.time() - 60}
        )

        consumer.close.assert_not_called()

    async def test_a_logout_revoked_after_the_socket_signed_in_closes_it(
        self,
    ):
        consumer = await _connected()

        await consumer.force_logout(
            {"type": "force.logout", "revoked_at": time.time() + 60}
        )

        consumer.close.assert_awaited_once_with(code=4003)


class TestForceLogoutSparesTheLoginThatMadeTheChange(SimpleTestCase):
    @staticmethod
    def _logout(kept, renewed):
        return {
            "type": "force.logout",
            "revoked_at": time.time() + 60,
            "kept_login": kept,
            "renewed_login": renewed,
        }

    async def test_its_socket_stays_open_through_one_change_after_another(
        self,
    ):
        consumer = await _connected(login="first")

        await consumer.force_logout(self._logout("first", "second"))
        await consumer.force_logout(self._logout("second", "third"))

        consumer.close.assert_not_called()

    async def test_its_socket_stays_open_when_the_push_arrives_twice(self):
        consumer = await _connected(login="first")

        await consumer.force_logout(self._logout("first", "second"))
        await consumer.force_logout(self._logout("first", "second"))

        consumer.close.assert_not_called()

    async def test_its_socket_closes_when_another_login_makes_the_next(self):
        consumer = await _connected(login="first")

        await consumer.force_logout(self._logout("first", "second"))
        await consumer.force_logout(self._logout("first", "third"))

        consumer.close.assert_awaited_once_with(code=4003)

    async def test_the_socket_of_another_login_closes(self):
        consumer = await _connected(login="other")

        await consumer.force_logout(self._logout("first", "second"))

        consumer.close.assert_awaited_once_with(code=4003)

    async def test_no_login_is_never_the_kept_one(self):
        consumer = await _connected(login=None)

        await consumer.force_logout(self._logout(None, None))

        consumer.close.assert_awaited_once_with(code=4003)


class TestAnEndedLoginClosesItsSocketsOnly(SimpleTestCase):
    async def test_the_socket_of_the_ended_login_closes(self):
        consumer = await _connected(login="ended")

        await consumer.login_ended(
            {"type": "login.ended", "logins": ["another", "ended"]}
        )

        consumer.close.assert_awaited_once_with(code=4003)

    async def test_the_sockets_of_the_customers_other_logins_stay(self):
        for login in ("other", None):
            consumer = await _connected(login=login)

            await consumer.login_ended(
                {"type": "login.ended", "logins": ["ended"]}
            )

            consumer.close.assert_not_called()

    async def test_the_socket_of_a_renewed_login_closes_with_it(self):
        consumer = await _connected(login="first")
        await consumer.force_logout(
            {
                "type": "force.logout",
                "revoked_at": time.time() + 60,
                "kept_login": "first",
                "renewed_login": "second",
            }
        )

        await consumer.login_ended(
            {"type": "login.ended", "logins": ["second"]}
        )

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
        consumer.scope = {"user": user}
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
                consumer.scope = {"user": user}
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
