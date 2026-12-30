import json
import logging
import time

from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.core.serializers.json import DjangoJSONEncoder
from uvicorn.protocols.utils import ClientDisconnected

from core.middleware import channels
from notification.groups import user_group

logger = logging.getLogger(__name__)

User = get_user_model()

# The heartbeat, a contract with the storefront's notifications socket
# (`app/plugins/websocket.client.ts`): it sends HEARTBEAT_PING every 30
# seconds and closes the socket when no answer comes back within 5. While
# nothing answered, every signed-in tab reconnected about every 36 seconds
# (storefront #414).
HEARTBEAT_PING = "ping"
HEARTBEAT_PONG = "pong"


class NotificationConsumer(AsyncWebsocketConsumer):
    user: AbstractBaseUser | AnonymousUser | None = None
    # The login the socket belongs to (``core.api.tokens.login_of``).
    login: int | None = None
    group_name: str | None = None
    # When it last looked whether its login goes on (``time.monotonic``), and
    # whether a look that failed was logged.
    looked_at: float = 0.0
    look_failed: bool = False
    login_ended: bool = False

    def _get_schema_name(self) -> str:
        tenant = self.scope.get("tenant")
        if tenant:
            return tenant.schema_name
        return "public"

    async def connect(self):
        try:
            logger.debug("NotificationConsumer connect called")
            self.user = self.scope["user"]
            self.login = self.scope.get("login")
            username = (
                self.user.username
                if not self.user.is_anonymous
                else "AnonymousUser"
            )
            logger.debug(f"User from scope: {username}")

            if self.user.is_anonymous:
                # Must accept the WebSocket handshake before sending a close
                # frame — the Channels protocol requires the handshake to
                # complete before application-level close codes are delivered.
                logger.warning("Anonymous user, closing connection")
                await self.accept()
                await self.close(code=4003)
            else:
                schema_name = self._get_schema_name()
                logger.debug(
                    f"Authenticated user: {self.user.username} "
                    f"(ID: {self.user.id})"
                )
                group_name = user_group(schema_name, self.user.id)

                logger.debug(f"Adding user to group: {group_name}")
                # Kept before joining: a join that fails half way (the
                # member is written, its expiry is not) is left again too.
                self.group_name = group_name
                await self.channel_layer.group_add(
                    group_name, self.channel_name
                )

                logger.debug("Accepting connection")
                await self.accept()
                logger.debug("Connection accepted")
                # The login may have ended since the ticket was spent, before
                # this socket was in the group that is told.
                await self._close_if_login_ended()
        except ClientDisconnected:
            # The client closed the socket before the handshake finished.
            # Leave any group already joined and let uvicorn handle the
            # disconnect without logging an error or calling close().
            logger.debug("Client disconnected during WebSocket handshake")
            await self._leave_group()
            raise
        except KeyError as e:
            logger.error(f"KeyError in connect: {e}")
            await self._leave_group()
            await self.close(code=4000)
        except Exception:
            logger.exception("Unexpected error in connect")
            await self._leave_group()
            await self.close(code=4500)

    async def _leave_group(self) -> None:
        if self.group_name is None:
            return
        group_name = self.group_name
        self.group_name = None
        logger.debug(f"Removing user from group: {group_name}")
        try:
            await self.channel_layer.group_discard(
                group_name, self.channel_name
            )
        except Exception:
            logger.exception(f"group_discard failed for group {group_name}")

    async def disconnect(self, code):
        logger.debug(
            f"NotificationConsumer disconnect called with code: {code}"
        )
        if not self.user:
            logger.debug("No user in disconnect")
            return

        if not self.user.is_anonymous:
            await self._leave_group()

    async def send_notification(self, event):
        if await self._closes_at_a_due_look():
            return
        logger.debug(f"Sending notification: {event}")
        await self.send(text_data=json.dumps(event, cls=DjangoJSONEncoder))

    async def force_logout(self, event):
        """
        Handler for group messages of type ``force.logout``
        (``user.tasks.push_force_logout``): a login of the user ended, so
        each of their sockets looks whether it was its own.
        """
        await self._close_if_login_ended()

    async def _close_if_login_ended(self) -> bool:
        """Close the socket with code 4003 when its login no longer exists,
        so the client knows it must sign in again, and say whether it did. A
        look that fails (the database is away) says nothing of the login: the
        socket stays, and the next one due looks again."""
        if self.login_ended:
            return True
        self.looked_at = time.monotonic()
        if self.login is not None:
            try:
                goes_on = await channels.login_goes_on(
                    self.login, self.scope.get("tenant")
                )
            except Exception:
                if not self.look_failed:
                    self.look_failed = True
                    logger.exception("Could not look whether a login goes on")
                return False
            if goes_on:
                return False
        logger.info(
            f"Login ended for user {getattr(self.user, 'pk', 'unknown')}"
        )
        self.login_ended = True
        await self._leave_group()
        await self.close(code=4003)
        return True

    async def _closes_at_a_due_look(self) -> bool:
        """Whether the socket's login has ended, for all that it is used for:
        many endings (a session that ran out, a deactivated customer) tell
        nobody. It looks at most once in ``NOTIFICATION_LOGIN_LOOK_SECONDS``."""
        due = self.looked_at + settings.NOTIFICATION_LOGIN_LOOK_SECONDS
        if not self.login_ended and time.monotonic() < due:
            return False
        return await self._close_if_login_ended()

    async def receive(self, text_data=None, bytes_data=None):
        # Server-push only: the heartbeat is the one client message that is
        # answered, so the socket stays open; anything else is discarded.
        if text_data == HEARTBEAT_PING:
            if not await self._closes_at_a_due_look():
                await self.send(text_data=HEARTBEAT_PONG)
            return
        logger.debug("Client message received and discarded (server-push only)")
