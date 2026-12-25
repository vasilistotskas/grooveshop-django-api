"""Authentication and permission for the store-admin agent surface.

``/api/v1/agent/staff/*`` on a store host serves the staff MCP server
(``/mcp/admin``, through the agent gateway). It accepts one credential: an
access token from the PLATFORM's issuer (``src/agent/staff.py``), bound to
this store's staff MCP server, whose holder is staff of this store now.
"""

from __future__ import annotations

from typing import Any

from allauth.idp.oidc.internal.oauthlib.server import get_server
from allauth.idp.oidc.internal.oauthlib.utils import (
    extract_params,
    get_validator_context,
)
from allauth.idp.oidc.models import Token
from django_tenants.utils import get_public_schema_name, schema_context
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import SAFE_METHODS, BasePermission

from agent.staff import (
    SCOPE_STAFF_BUILDER_READ,
    SCOPE_STAFF_BUILDER_WRITE,
    role_permission_holds,
    store_staff_mcp_resource,
)
from tenant.auth_backends import (
    AGENT_CLIENT_ATTR,
    AGENT_CLIENT_ID_ATTR,
    PLATFORM_IDENTITY_ATTR,
)
from tenant.membership import get_current_tenant, get_membership
from tenant.permissions import IsStaffAiAccessEnabled
from tenant.staff_actors import agent_client

# The challenge realm the gateway reads a 401 by, as for the shoppers'
# ``realm="agent"``.
STAFF_AGENT_REALM = 'Bearer realm="agent-staff"'

#: The code of a refusal for a scope the AI app was not granted when it
#: was connected: the person connects it again and allows it.
SCOPE_NOT_GRANTED = "scope_not_granted"


class StaffAgentTokenAuthentication(BaseAuthentication):
    """Accept a platform-issued access token for this store's staff tools.

    - **Looked up in the public schema only.** The platform's issuer
      keeps its tokens there; a store's own issuer keeps its customers'
      tokens in the store's schema, so a customer token is never found
      here and gets the 401 any unknown token gets.
    - **Bound to this store.** The token's one resource must be this
      store's ``/mcp/admin``. A token connected to another store is
      invalid here, not short of a scope: 401, so the client connects
      again rather than retrying.
    - **Staff of this store, now.** The holder must be active, still
      ``is_staff`` (the platform's revocation flag) and hold an active
      membership in the store on the connection. Each is read on every
      call, so removing someone from the team ends their AI app's access
      at its next call, not when the token expires.

    The user comes back stamped with ``PLATFORM_IDENTITY_ATTR``, as from
    the admin login and the staff API token, so the role backend answers
    for it, and with ``AGENT_CLIENT_ATTR``: the name of the AI app the
    token was issued to (its id when it registered no name), so what the
    app writes is credited to it (``tenant.staff_actors.agent_client``).
    """

    def authenticate(self, request) -> tuple[Any, Any] | None:
        with schema_context(get_public_schema_name()):
            valid, orequest = get_server().verify_request(
                *extract_params(request), scopes=[]
            )
            if not valid:
                return None
            access_token = get_validator_context().access_token
            # Read every related row while the public schema is bound:
            # the user table of the store's schema holds its customers.
            user = orequest.user
            resources = access_token.get_resources() if access_token else []
            client = access_token.client if access_token else None
            app = (client.name.strip() or client.id) if client else None
            app_id = client.id if client else None
        if access_token is None or user is None:
            return None
        if app is None:
            # allauth issues every token to a client; one without would
            # be treated as a person, with a person's right to publish.
            raise AuthenticationFailed("This token was issued to no app.")
        if resources != [store_staff_mcp_resource()]:
            raise AuthenticationFailed("Invalid target resource.")
        problem = store_staff_problem(user)
        if problem is not None:
            raise AuthenticationFailed(problem)
        setattr(user, AGENT_CLIENT_ATTR, app)
        setattr(user, AGENT_CLIENT_ID_ATTR, app_id)
        return user, access_token

    def authenticate_header(self, request) -> str:
        return STAFF_AGENT_REALM


class StaffAgentTokenScheme(OpenApiAuthenticationExtension):
    """``StaffAgentTokenAuthentication`` in the OpenAPI schema: an AI
    app's OAuth access token for its person, ``Authorization: Bearer``
    (``staffAgentAuth``)."""

    target_class = "agent.staff_auth.StaffAgentTokenAuthentication"
    name = "staffAgentAuth"

    def get_security_definition(self, auto_schema):
        return {
            "type": "http",
            "scheme": "bearer",
            "description": (
                "An access token the platform issued to an AI app for a "
                "staff member, bound to this store's /mcp/admin."
            ),
        }


def store_staff_problem(user: Any) -> str | None:
    """Why *user*, read from the public schema, may not use the staff
    tools of the store on the connection now, or None when they may.

    Active, still ``is_staff`` (the platform's revocation flag) and on the
    store's team: what a token's holder is held to on every call, and what
    the person whose AI app proposed a change is held to again when it is
    applied (``agent.actions.proposals``). Stamps *user* as a platform
    identity, since it was read from the public schema, so the role
    backend answers for it.
    """
    if not (user.is_active and user.is_staff):
        return "This account cannot use staff tools."
    setattr(user, PLATFORM_IDENTITY_ATTR, True)
    if get_membership(user, get_current_tenant()) is None:
        return "Not a member of this store's team."
    return None


def connected_scopes(user: Any, client_id: str | None) -> set[str] | None:
    """The scopes the AI app *client_id* still holds from *user* for the
    store on the connection, or None when it is no longer connected: the
    scopes of its live access and refresh tokens whose one resource is
    this store's staff MCP server, the resource
    ``StaffAgentTokenAuthentication`` requires.

    Live as allauth judges a token (``Token.is_valid``: not expired, its
    holder active, issued before their last password change); a
    disconnected app's tokens are deleted. Read in the public schema,
    where the platform's issuer keeps them, in one query.
    """
    if client_id is None:
        return None
    resource = store_staff_mcp_resource()
    with schema_context(get_public_schema_name()):
        tokens = [
            token
            for token in Token.objects.all()
            .valid()
            .filter(
                user_id=user.pk,
                client_id=client_id,
                type__in=[Token.Type.ACCESS_TOKEN, Token.Type.REFRESH_TOKEN],
                data__resources=[resource],
            )
            .select_related("user")
            if token.is_valid()
        ]
    if not tokens:
        return None
    return {scope for token in tokens for scope in token.get_scopes()}


def granted_scopes(request) -> set[str]:
    token = request.auth
    return set(token.get_scopes()) if token is not None else set()


class HasStaffScope(BasePermission):
    """The token holds the view's scope and the role holds its permission.

    The scope is what the person let the AI app do on the consent page;
    the permission is what the person may do in the store today. Both
    must hold, so a role lowered after consent narrows the app at once.
    A view names its scope in ``staff_scope``.
    """

    def has_permission(self, request, view) -> bool:
        scope = view.staff_scope
        user = request.user
        return (
            user is not None
            and user.is_authenticated
            and scope in granted_scopes(request)
            and role_permission_holds(user, scope)
        )


class AgentBuilderAccess(BasePermission):
    """What an AI app's token must hold on the page builder's staff routes.

    A request that is not an AI app's passes untouched: a person is judged
    by the view's own permission. An AI app also needs the store's
    ``staff_ai_access`` switch on (404 otherwise, like the rest of the
    staff surface) and a scope granted on the consent page whose role
    permission its person holds: a read (GET, HEAD, OPTIONS) takes
    ``admin:builder:read`` (``view``) or ``admin:builder:write``
    (``change``), anything else ``admin:builder:write`` alone, so a STAFF
    member's app may read and never write. The builder's services then
    refuse it every publish (``builder.services.access.require_permission``) and
    every change to the media library (``builder.media_services``).
    """

    #: A request that is not an AI app's passes untouched: this class never
    #: refuses a person; the view's own permission judges them.
    admits_anonymous = True

    def has_permission(self, request, view) -> bool:
        if agent_client(request.user) is None:
            return True
        if not IsStaffAiAccessEnabled().has_permission(request, view):
            return False
        usable = (
            (SCOPE_STAFF_BUILDER_READ, SCOPE_STAFF_BUILDER_WRITE)
            if request.method in SAFE_METHODS
            else (SCOPE_STAFF_BUILDER_WRITE,)
        )
        granted = granted_scopes(request)
        return any(
            scope in granted and role_permission_holds(request.user, scope)
            for scope in usable
        )
