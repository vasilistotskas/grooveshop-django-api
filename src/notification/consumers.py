import json
import logging
import time

from channels.generic.websocket import AsyncWebsocketConsumer
from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.core.serializers.json import DjangoJSONEncoder
from uvicorn.protocols.utils import ClientDisconnected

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
    # When this socket's ticket was accepted: the middleware refuses a
    # ticket whose login has ended, so a socket accepted after a revocation
    # belongs to a login that revocation did not end.
    authenticated_at: float | None = None
    # The login the socket belongs to (the digest of its API token).
    login: str | None = None
    group_name: str | None = None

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
                self.authenticated_at = time.time()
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
        logger.debug(f"Sending notification: {event}")
        await self.send(text_data=json.dumps(event, cls=DjangoJSONEncoder))

    async def force_logout(self, event):
        """
        Handler for group messages of type ``force.logout``.

        Broadcast by ``src/user/signals.py`` after Knox tokens are revoked
        (password change, email change).  Closes the WebSocket with code
        4003 so connected clients know they must re-authenticate.

        One login may go on: the session that confirmed a new email address
        (``user.services.logins``). Its sockets stay open, and belong to the
        token that replaced theirs from now on, so the next change spares
        them too, as does a second delivery of the same push.
        """
        user_pk = getattr(self.user, "pk", "unknown")
        spared = (event.get("kept_login"), event.get("renewed_login"))
        if self.login is not None and self.login in spared:
            self.login = event["renewed_login"]
            logger.info(f"Force-logout for user {user_pk} spares this login")
            return
        # The push follows the change on Celery and can arrive after the
        # user signed in again: that newer socket is not the one revoked.
        if (
            self.authenticated_at is not None
            and self.authenticated_at > event["revoked_at"]
        ):
            logger.info(
                f"Force-logout for user {user_pk} predates this socket; kept"
            )
            return
        logger.info(f"Force-logout WebSocket for user {user_pk}")
        await self.close(code=4003)

    async def login_ended(self, event):
        """Handler for group messages of type ``login.ended``: some of the
        user's logins ended (``user.tasks.push_login_ended``). Only their
        sockets close, with the code of a forced logout."""
        if self.login in event["logins"]:
            logger.info(
                f"Login ended for user {getattr(self.user, 'pk', 'unknown')}"
            )
            await self.close(code=4003)

    async def receive(self, text_data=None, bytes_data=None):
        # Server-push only: the heartbeat is the one client message that is
        # answered, so the socket stays open; anything else is discarded.
        if text_data == HEARTBEAT_PING:
            await self.send(text_data=HEARTBEAT_PONG)
            return
        logger.debug("Client message received and discarded (server-push only)")
