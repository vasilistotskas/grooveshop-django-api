from typing import Any

from allauth.idp.oidc.adapter import DefaultOIDCAdapter
from allauth.idp.oidc.internal.resources import is_resources_subset
from allauth.idp.oidc.models import Client
from django.core.exceptions import ValidationError
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _

from agent.staff import (
    SCOPE_OFFLINE_ACCESS,
    STAFF_CLIENT_SCOPES,
    STAFF_SCOPE_DISPLAY,
    on_platform_issuer,
    store_for_staff_resource,
)
from tenant.membership import get_current_tenant

# Scopes AI agents may request when linking a shopper's account. The
# per-client granted set lives on each ``allauth.idp.oidc.Client`` row;
# this list is what the agent-facing API enforces (see src/agent/views.py)
# and what the consent screen can display.
SCOPE_ORDERS_READ = "orders:read"
SCOPE_LOYALTY_READ = "loyalty:read"
SCOPE_FAVOURITES_READ = "favourites:read"

# What a linking client may ask for. The storefront's protected-resource
# metadata (``oauth-protected-resource/mcp.get.ts``) names the same list.
LINKING_SCOPES = (
    "openid",
    "profile",
    "email",
    SCOPE_ORDERS_READ,
    SCOPE_LOYALTY_READ,
    SCOPE_FAVOURITES_READ,
)

# What a client registered on a store's issuer may ask for: the linking
# scopes and ``offline_access``, which hosted AI apps ask for on every
# authorization (allauth issues refresh tokens whatever the scope, so it
# opens nothing). The staff issuer's twin is ``STAFF_CLIENT_SCOPES``.
LINKING_CLIENT_SCOPES = (*LINKING_SCOPES, SCOPE_OFFLINE_ACCESS)

# Grant types a client of either issuer may register: identity linking
# is a person consenting (authorization code + PKCE) and the refresh of
# that grant. The device flow is left out of the platform's issuer: its
# verification page signs people in through allauth's account login, which
# knows neither the staff lockouts nor the superuser's second factor.
# Client credentials names no person, and nothing here is for a machine.
CLIENT_GRANT_TYPES: frozenset[str] = frozenset(
    {Client.GrantType.AUTHORIZATION_CODE, Client.GrantType.REFRESH_TOKEN}
)


# Where a store's MCP server lives on its own domain, routed to the agent
# gateway.
MCP_RESOURCE_PATH = "/mcp"


def store_mcp_resource() -> str:
    """The resource a linking client binds its token to (RFC 8707).

    The storefront's protected-resource metadata names this URL, on the
    store's primary domain and always over https. It is read from the
    store, not the request: a request reaches this API through other
    hosts and schemes than the one the token was bound to.
    """
    tenant = get_current_tenant()
    assert tenant is not None  # the store's own MCP server
    domain = tenant.get_primary_domain().domain
    return f"https://{domain}{MCP_RESOURCE_PATH}"


class AgentOIDCAdapter(DefaultOIDCAdapter):
    """The two issuers this API runs: a store's, and the platform's.

    On a store host (the store's schema) the issuer links that store's
    CUSTOMERS to an AI agent, for the shopper tools on ``/mcp``. On the
    platform host (the public schema) it connects a store's STAFF, for
    the store-admin tools on ``/mcp/admin`` (``src/agent/staff.py``). Each
    hook answers for the issuer serving the request.
    """

    def get_scope_choices(self) -> list[tuple[str, str | Promise]]:
        """The scopes the issuer serving the request supports, with their
        consent-screen labels: a store's offers its customers' scopes, the
        platform's its staff scopes, each beside OpenID's own.

        allauth refuses a registration that asks for a scope outside this
        list, so a client cannot register for the other issuer's scopes; at
        authorization it checks a request against the scopes the client
        registered. Beside that, the schema a token lives in keeps the two
        apart (a store's token never opens a staff route,
        ``agent.staff_auth``).
        """
        if on_platform_issuer():
            return [*super().get_scope_choices(), *STAFF_SCOPE_DISPLAY.items()]
        return [
            *super().get_scope_choices(),
            (SCOPE_ORDERS_READ, _("View your orders and their status")),
            (SCOPE_LOYALTY_READ, _("View your loyalty points and tier")),
            (SCOPE_FAVOURITES_READ, _("View your favourite products")),
            (SCOPE_OFFLINE_ACCESS, STAFF_SCOPE_DISPLAY[SCOPE_OFFLINE_ACCESS]),
        ]

    def get_dcr_default_scopes(
        self, *, client: Client, **kwargs: Any
    ) -> list[str]:
        """What a client that names no scopes is registered for.

        Registration may omit ``scope`` (RFC 7591), and allauth then
        registers its ``IDP_OIDC_DCR_DEFAULT_SCOPES`` (OpenID's own alone),
        so a client could never ask for what it came for. Each issuer
        registers its own: linking on a store's, the staff scopes on the
        platform's. What the token finally holds is still what the person
        grants on the consent screen.
        """
        if on_platform_issuer():
            return list(STAFF_CLIENT_SCOPES)
        return list(LINKING_CLIENT_SCOPES)

    def populate_server_metadata(
        self, data: dict[str, str | list[str]]
    ) -> None:
        """Name the scopes this issuer offers, which allauth's list omits."""
        super().populate_server_metadata(data)
        data["grant_types_supported"] = sorted(CLIENT_GRANT_TYPES)
        if on_platform_issuer():
            data["scopes_supported"] = list(STAFF_CLIENT_SCOPES)
            # The device flow's routes are not served on this issuer.
            data.pop("device_authorization_endpoint", None)
            return
        data["scopes_supported"] = list(LINKING_CLIENT_SCOPES)

    def validate_client_registration(
        self, *, client: Client, client_metadata: dict[str, Any], **kwargs: Any
    ) -> None:
        """Register a client for the grants this issuer offers.

        Only ``CLIENT_GRANT_TYPES``, whatever the client asks for; a staff
        client also holds every staff scope.
        """
        super().validate_client_registration(
            client=client, client_metadata=client_metadata, **kwargs
        )
        if not set(client.get_grant_types()) <= CLIENT_GRANT_TYPES:
            raise ValidationError(
                "Only the authorization code and refresh token grants "
                "are offered here."
            )
        if on_platform_issuer():
            self._register_staff_client(client)

    @staticmethod
    def _register_staff_client(client: Client) -> None:
        """Hold a staff client to the staff scopes.

        A client that names some of them, or none (registration may omit
        ``scope``), gets every staff scope, since the consent page and the
        person's role decide what a token holds. A store's scopes never
        reach here: allauth refuses them at registration
        (``get_scope_choices``).
        """
        client.set_scopes(list(STAFF_CLIENT_SCOPES))

    def validate_resource_uris(self, *, uris: list[str], **kwargs: Any) -> None:
        """Refuse at issue a token the agent API would refuse in use."""
        if on_platform_issuer():
            # A staff token binds exactly one store's staff MCP server;
            # whether the person may connect it is decided at consent,
            # where the person is known (``agent.staff_connect``).
            # The token request names it too, as MCP clients must: with
            # none there is no store to bind the token to (RFC 8707
            # section 2.1 lets an issuer refuse it with ``invalid_target``).
            # A refresh is the exception: its grant already holds the
            # store, and allauth issues the token for the grant's
            # resource when the request names none, and refuses one
            # outside it with ``invalid_target`` (RFC 8707 section 2.2).
            if not uris:
                if self._is_refresh_request():
                    return
                raise ValidationError(
                    "A resource is required: a store's staff MCP server."
                )
            if len(uris) != 1 or store_for_staff_resource(uris[0]) is None:
                raise ValidationError(
                    "Resource is not a store's staff MCP server."
                )
            return
        store_resource = store_mcp_resource()
        for uri in uris:
            if not is_resources_subset([store_resource], [uri]):
                raise ValidationError(
                    "Resource is not this store's MCP server."
                )

    def _is_refresh_request(self) -> bool:
        """Whether the request served is a refresh_token grant."""
        return (
            self.request is not None
            and self.request.method == "POST"
            and self.request.POST.get("grant_type")
            == Client.GrantType.REFRESH_TOKEN
        )
