import logging
from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.middleware import BaseMiddleware
from django.contrib.auth.models import AnonymousUser
from django_tenants import utils as tenant_utils
from knox.models import get_token_model

from core import tickets
from core.api.tokens import is_auth_token_live, is_login_live, login_of

logger = logging.getLogger(__name__)


@database_sync_to_async
def authenticate_ticket(ticket: str, tenant=None):
    """Consume a single-use WebSocket ticket: the user it signs in and the
    login it names (the key of the session its Knox token was given to), or an
    anonymous user and ``None``.

    Runs inside ``tenant_context(tenant)``. ``TenantWebsocketMiddleware``
    resolves the tenant into ``scope`` but deliberately does not touch
    the DB connection, and ``database_sync_to_async`` hands this body to
    asgiref's process-wide executor thread — whose ``connection.tenant``
    is whatever the last request on that thread left behind. Without the
    binding the cache key is built with the wrong schema prefix (the
    ticket was written under the requesting tenant's), so the GETDEL
    misses and a legitimate connection is closed as anonymous; when it
    does hit, the user row is read from whichever schema happened to be
    active, which decides whether the connection joins the tenant's
    staff broadcast group.

    The ticket is deleted on first read so intercepted values can't be
    replayed — a legitimate client never sends the same ticket twice
    because tickets map 1:1 to connection attempts.

    The ticket is spent by ``core.tickets``: an atomic Redis GETDEL, so
    concurrent connection attempts with the same value can never both
    succeed.

    Also verifies that the login the ticket names is still live. If its
    Knox token was revoked (e.g. password/email change) between ticket
    minting and WS connect, the connection is denied even though the ticket
    itself is still valid, and although another login of the same customer
    may go on (the session that changed the email address).
    """
    if not ticket:
        return AnonymousUser(), None

    if tenant is None:
        return _authenticate_ticket_inner(ticket, get_token_model())
    with tenant_utils.tenant_context(tenant):
        return _authenticate_ticket_inner(ticket, get_token_model())


def _authenticate_ticket_inner(ticket: str, token_model):
    """Ticket consumption proper — always called with the tenant's
    schema already bound by the caller."""
    login = tickets.spend(tickets.WEBSOCKET, ticket)
    if login is None:
        return AnonymousUser(), None

    # Revoked since the ticket was minted, e.g. by a password change.
    token = (
        token_model.objects.select_related("user").filter(digest=login).first()
    )
    if token is None:
        logger.info("WS ticket rejected: its login was revoked")
        return AnonymousUser(), None

    # Every socket identity is a shopper, and a store with customer
    # accounts off signs none in: a ticket minted before the switch-off
    # opens no session either (``is_auth_token_live``).
    if not token.user.is_active or not is_auth_token_live(token.user_id, login):
        return AnonymousUser(), None

    return token.user, login_of(login)


@database_sync_to_async
def login_goes_on(session_key: str, tenant=None) -> bool:
    """Whether the login of an open socket still exists, in the schema of the
    store it is connected to (``authenticate_ticket`` says why it is bound)."""
    if tenant is None:
        return is_login_live(session_key)
    with tenant_utils.tenant_context(tenant):
        return is_login_live(session_key)


class TokenAuthMiddleware(BaseMiddleware):
    async def __call__(self, scope, receive, send):
        query_string = scope.get("query_string", b"").decode()
        query_params = parse_qs(query_string)

        ticket = query_params.get("ticket", [None])[0]

        # Resolve the ticket in the CONNECTING tenant's schema.
        # ``TenantWebsocketMiddleware`` runs outside this one and has
        # already put the tenant in the scope. Cross-tenant replay is
        # structural: the ticket cache key and the knox token table are
        # both schema-scoped, so a ticket minted on one tenant finds
        # nothing on another and the connection stays anonymous.
        tenant = scope.get("tenant")
        if ticket:
            user, login = await authenticate_ticket(ticket, tenant)
        else:
            user, login = AnonymousUser(), None

        scope["user"] = user
        # Which of the user's logins this socket belongs to: it closes when
        # that one ends (``NotificationConsumer``). Kept in this process only:
        # the key is the session's secret.
        scope["login"] = login

        return await super().__call__(scope, receive, send)


def TokenAuthMiddlewareStack(inner):
    return TokenAuthMiddleware(inner)
