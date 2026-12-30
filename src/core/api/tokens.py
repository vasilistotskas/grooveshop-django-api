from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from allauth.headless.tokens.strategies.sessions import (
    SessionTokenStrategy as BaseSessionTokenStrategy,
)
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY
from django.contrib.sessions.backends.base import SessionBase
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.plumbing import build_bearer_security_scheme_object
from knox.auth import TokenAuthentication as KnoxTokenAuthentication
from knox.models import get_token_model
from knox.settings import knox_settings
from rest_framework import exceptions
from rest_framework.authentication import get_authorization_header

from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.customer_accounts import customer_accounts_on

AuthToken = get_token_model()

# Hard lifetime cap for Knox tokens when AUTO_REFRESH is enabled.
# AUTO_REFRESH_MAX_TTL (set in REST_KNOX) caps *renewal* — the expiry
# field is never pushed beyond created + MAX_TTL. But an already-issued
# token whose expiry was set before the cap was introduced could still
# have a far-future expiry. This additional check in authenticate_credentials
# rejects any token whose *creation* timestamp is older than
# KNOX_ABSOLUTE_MAX_AGE regardless of its expiry field, closing that gap.
#
# Value: 30 days — long enough that a user who opens the app daily never
# sees an unexpected logout, short enough to bound the blast radius if a
# token is compromised without the user noticing.
KNOX_ABSOLUTE_MAX_AGE: timedelta = getattr(
    settings, "KNOX_ABSOLUTE_MAX_AGE", timedelta(days=30)
)


class BoundedTokenAuthentication(KnoxTokenAuthentication):
    """Knox TokenAuthentication with an absolute per-token lifetime cap.

    Rejects tokens older than ``KNOX_ABSOLUTE_MAX_AGE`` regardless of
    their ``expiry`` field (see the module docstring) — a rolling
    ``AUTO_REFRESH`` window otherwise lets a single token live forever.

    Cross-tenant replay needs no check here: knox sits in TENANT_APPS
    only, so ``knox_authtoken`` is a per-schema table and a token minted
    on one tenant does not exist in another's. That is structural, not
    defence in depth.

    A customer token is no sign-in on a store whose customer accounts are
    off (``tenant.customer_accounts``): the request goes on as a guest's,
    before the token is looked up, so presenting it does not renew it
    either. ``customer_tokens`` says whether this class authenticates
    customers; the staff subclass does not.

    Wired into ``REST_FRAMEWORK.DEFAULT_AUTHENTICATION_CLASSES`` in settings
    in place of ``knox.auth.TokenAuthentication``.
    """

    customer_tokens: bool = True

    def authenticate(self, request):
        if (
            self.customer_tokens
            and self._carries_my_keyword(request)
            and not customer_accounts_on()
        ):
            return None
        return super().authenticate(request)

    def _carries_my_keyword(self, request) -> bool:
        """Whether the request presents a token this class would read, so
        a request without one costs no settings read."""
        auth = get_authorization_header(request).split()
        keyword = self.authenticate_header(request).encode()
        return bool(auth) and auth[0].lower() == keyword.lower()

    @staticmethod
    def enforce_absolute_age(auth_token) -> None:
        """Reject (and delete) a token older than the absolute cap.

        A method of its own so
        ``tenant.api_tokens.PlatformStaffTokenAuthentication`` — which
        cannot call ``authenticate_credentials`` here because knox's
        implementation hardwires ``get_token_model()`` — applies the
        SAME cap to staff tokens instead of quietly diverging.
        """
        age = timezone.now() - auth_token.created
        if age > KNOX_ABSOLUTE_MAX_AGE:
            auth_token.delete()
            raise exceptions.AuthenticationFailed(
                _(
                    "Token has exceeded its maximum lifetime. "
                    "Please log in again."
                ),
                code="token_expired",
            )

    def authenticate_credentials(self, token):
        user, auth_token = super().authenticate_credentials(token)

        # 1. Absolute age cap.
        self.enforce_absolute_age(auth_token)

        # 2. Tenant binding needs no check here: knox is in TENANT_APPS
        # only, so ``knox_authtoken`` is a per-schema table and a token
        # minted on tenant A literally does not exist in tenant B's
        # table — ``authenticate_credentials`` above fails to find it and
        # raises before reaching this point. Verified on staging: a
        # webside token returns 401 on another tenant's API host.
        #
        # This used to additionally require a ``UserTenantMembership``.
        # That table lives in the public schema with an FK to
        # ``public.user_useraccount``, while shoppers are created in
        # their tenant's schema — so the check rejected every ordinary
        # customer, and the grant that tried to satisfy it made signup
        # 500. Membership is now a staff-only concept (see
        # ``admin.admin.MyAdminSite.has_permission``), and gating
        # customer API access on it was never what isolated them.
        return user, auth_token


def is_auth_token_live(user_id: int, digest: str) -> bool:
    """Whether the knox token with this digest is still a valid login.

    For credentials derived from a login (the cart agent token) that must
    stop working the moment it ends: a sign-out, a session ended from
    another and a password change delete the row
    (``user.services.logins``), and the expiry and absolute-age caps apply
    as they do to ``BoundedTokenAuthentication``, and none is live on a
    store whose customer accounts are off. Read-only: it neither renews nor
    deletes the token.
    """
    if not customer_accounts_on():
        return False
    auth_token = AuthToken.objects.filter(
        user_id=user_id, digest=digest
    ).first()
    if auth_token is None:
        return False
    now = timezone.now()
    if auth_token.expiry is not None and auth_token.expiry <= now:
        return False
    return now - auth_token.created <= KNOX_ABSOLUTE_MAX_AGE


#: The session's note of the API token it was last given, by digest: which of
#: a customer's tokens is this session's own.
_SESSION_LOGIN = "grooveshop_login"


def session_login(session: Mapping[str, Any] | SessionBase) -> str | None:
    """The digest of the API token *session* was given; ``None`` for one that
    was given none (allauth's own pages) or signed in before the note was
    kept."""
    return session.get(_SESSION_LOGIN)


class SessionTokenStrategy(BaseSessionTokenStrategy):
    def lookup_session(self, session_token):
        """The headless API takes only a store customer's session."""
        session = super().lookup_session(session_token)
        if (
            session is None
            or session.get(BACKEND_SESSION_KEY) == PLATFORM_STAFF_BACKEND_PATH
        ):
            return None
        return session

    def create_access_token(self, request):
        user = request.user
        limit = knox_settings.TOKEN_LIMIT_PER_USER
        if limit is not None:
            qs = AuthToken.objects.filter(user=user).order_by("created")
            excess = qs.count() - (limit - 1)  # leave room for the new token
            if excess > 0:
                pks = list(qs.values_list("pk", flat=True)[:excess])
                AuthToken.objects.filter(pk__in=pks).delete()
        instance, token = AuthToken.objects.create(user)
        request.session[_SESSION_LOGIN] = instance.digest
        return token


class BoundedTokenScheme(OpenApiAuthenticationExtension):
    """``BoundedTokenAuthentication`` in the OpenAPI schema: a customer's
    API token, sent with knox's prefix (``tokenAuth``)."""

    target_class = "core.api.tokens.BoundedTokenAuthentication"
    name = "tokenAuth"

    def get_security_definition(self, auto_schema):
        return build_bearer_security_scheme_object(
            header_name="Authorization",
            token_prefix=knox_settings.AUTH_HEADER_PREFIX,
        )
