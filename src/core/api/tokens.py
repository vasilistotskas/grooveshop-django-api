from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from allauth.core.internal.sessionkit import get_session_user
from allauth.headless.tokens.strategies.sessions import (
    SessionTokenStrategy as BaseSessionTokenStrategy,
)
from django.apps import apps
from django.conf import settings
from django.contrib.auth import (
    BACKEND_SESSION_KEY,
    HASH_SESSION_KEY,
    SESSION_KEY,
    get_user_model,
)
from django.contrib.sessions.models import Session
from django.core.exceptions import ObjectNotUpdated
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext_lazy as _
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.plumbing import build_bearer_security_scheme_object
from knox.auth import TokenAuthentication as KnoxTokenAuthentication
from knox.models import get_token_model
from knox.settings import knox_settings
from rest_framework import exceptions
from rest_framework.authentication import get_authorization_header
lazy from allauth.usersessions.models import UserSession

from core.session_store import settle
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
# Value: 30 days. A customer who comes every day signs in again in the course of
# the thirtieth: the token is renewed by use up to this cap (knox skips a
# renewal that adds less than a day, so the last one can fall short of it), and
# its session lives as long as the token
# (``BoundedTokenAuthentication.renew_token``).
KNOX_ABSOLUTE_MAX_AGE: timedelta = getattr(
    settings, "KNOX_ABSOLUTE_MAX_AGE", timedelta(days=30)
)


def _past_its_age(since: datetime) -> bool:
    """Whether a login, or a token, that counts from *since* has ended."""
    return timezone.now() - since > KNOX_ABSOLUTE_MAX_AGE


def is_auth_hash_of(auth_hash: str, user: Any) -> bool:
    """Whether *auth_hash* is of the password *user* has now, made with the
    secret key or one that it replaced (``SECRET_KEY_FALLBACKS``)."""
    return any(
        constant_time_compare(auth_hash, now)
        for now in (
            user.get_session_auth_hash(),
            *user.get_session_auth_fallback_hash(),
        )
    )


def live_sessions() -> QuerySet:
    """The session rows that have not expired. A session without one signs
    nobody in, whatever its cache entry says."""
    return Session.objects.filter(expire_date__gt=timezone.now())


def session_data_signs_in(
    data: str | None, user: Any, *, staff: bool = False
) -> bool:
    """Whether a live session row holding *data* (``None``: there is none)
    signs *user* in, by the rule of ``django.contrib.auth.get_user``: it names
    this account, through a backend that is still used, with the hash of the
    password it has now. ``staff`` says whose account *user* is: the
    platform's, or the store's customer.

    The hash is in the session's data and nowhere else, so the data is
    decoded.
    """
    if data is None or not user.is_active:
        return False
    session = Session(session_data=data).get_decoded()
    backend = session.get(BACKEND_SESSION_KEY)
    if (
        backend not in settings.AUTHENTICATION_BACKENDS
        or (backend == PLATFORM_STAFF_BACKEND_PATH) is not staff
        or session.get(SESSION_KEY) != str(user.pk)
    ):
        return False
    return is_auth_hash_of(session.get(HASH_SESSION_KEY, ""), user)


def session_signs_in(
    session_keys: Iterable[str] | QuerySet, user: Any, *, staff: bool = False
) -> bool:
    """``session_data_signs_in`` for the session under *session_keys* (one
    key, or a query of one). One query."""
    data = (
        live_sessions()
        .filter(session_key__in=session_keys)
        .values_list("session_data", flat=True)
        .first()
    )
    return session_data_signs_in(data, user, staff=staff)


def _login_tokens() -> QuerySet:
    """``core`` imports no domain app, so not the model."""
    return apps.get_model("user", "LoginToken").objects.all()


def _sessions_given(auth_token) -> QuerySet:
    """The key of the session this customer token was given to, as a query."""
    return (
        _login_tokens().filter(digest=auth_token.digest).values("session_key")
    )


def session_key_of(auth_token) -> str | None:
    """The key, today, of the session this customer token was given to."""
    return (
        _sessions_given(auth_token)
        .values_list("session_key", flat=True)
        .first()
    )


def _login_exists(auth_token) -> bool:
    """Whether the login this customer token was given to still exists. A
    token with no link to a session has none."""
    return session_signs_in(_sessions_given(auth_token), auth_token.user)


class BoundedTokenAuthentication(KnoxTokenAuthentication):
    """Knox TokenAuthentication for a token that works only while the login
    it was given to exists, and never past an absolute lifetime.

    The login is looked up on every request (``_login_exists``), so however
    a session ends, its token is refused from then on.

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
        try:
            return super().authenticate(request)
        except ObjectNotUpdated:
            # Deleted by an ending while knox renewed it.
            raise exceptions.AuthenticationFailed(
                _("Invalid token."), code="invalid_token"
            ) from None

    def renew_token(self, auth_token) -> None:
        """Nothing yet: knox calls this before anything else is known of the
        token. ``_renew_login`` does it for one that is accepted."""

    def renew_in_knox(self, auth_token) -> None:
        super().renew_token(auth_token)

    def _renew_login(self, auth_token) -> None:
        """knox's renewal, once a day at most, and the customer's session with
        it: nothing else moves the session's end, and the token ends with it.
        One statement, for a row that is there and has not expired; one that
        ends later than the token stays as it is."""
        before = auth_token.expiry
        self.renew_in_knox(auth_token)
        renewed = (
            auth_token.expiry - before
        ).total_seconds() > knox_settings.MIN_REFRESH_INTERVAL
        if renewed:
            live_sessions().filter(
                session_key__in=_sessions_given(auth_token),
                expire_date__lt=auth_token.expiry,
            ).update(expire_date=auth_token.expiry)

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
        if _past_its_age(auth_token.created):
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

        if not _login_exists(auth_token):
            raise exceptions.AuthenticationFailed(
                _("Invalid token."), code="invalid_token"
            )
        if knox_settings.AUTO_REFRESH and auth_token.expiry:
            self._renew_login(auth_token)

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
    stop working the moment it ends: the login must exist and the expiry and
    absolute-age caps apply as they do to ``BoundedTokenAuthentication``, and
    none is live on a store whose customer accounts are off. Read-only: it
    neither renews nor deletes the token.
    """
    if not customer_accounts_on():
        return False
    auth_token = (
        AuthToken.objects.select_related("user")
        .filter(user_id=user_id, digest=digest)
        .first()
    )
    if auth_token is None:
        return False
    if auth_token.expiry is not None and auth_token.expiry <= timezone.now():
        return False
    if _past_its_age(auth_token.created):
        return False
    return _login_exists(auth_token)


def login_of(digest: str) -> int | None:
    """The login the token with this digest was given to, by the id of
    allauth's row of its session: that stays when the session gets another
    token or a new key."""
    return (
        UserSession.objects.filter(
            session_key__in=_login_tokens()
            .filter(digest=digest)
            .values("session_key")
        )
        .values_list("pk", flat=True)
        .first()
    )


def is_login_live(login: int) -> bool:
    """Whether the session of this login (``login_of``) still signs its
    customer in, whatever token it has by now, and the login is not past its
    age: what an open socket asks."""
    if not customer_accounts_on():
        return False
    rows = UserSession.objects.filter(pk=login)
    row = rows.select_related("user").first()
    if row is None or _past_its_age(row.created_at):
        return False
    # The key is read again with the session, in one statement: it may be
    # moving to a new one.
    return session_signs_in(rows.values("session_key"), row.user)


def _tokens_that_work() -> QuerySet:
    """The API tokens that neither ran out nor are past their age."""
    now = timezone.now()
    return AuthToken.objects.filter(
        Q(expiry=None) | Q(expiry__gt=now),
        created__gt=now - KNOX_ABSOLUTE_MAX_AGE,
    )


def date_token(session_key: str, signed_in: datetime) -> None:
    """The token *session_key* has goes on as one given at *signed_in*: the
    customer signed in once more in that session. One that is refused already
    stays so, and the answer brings another."""
    # ``public``, where staff sign in, has no customer tokens: only a link
    # leads to their table.
    digests = list(
        _login_tokens()
        .filter(session_key=session_key)
        .values_list("digest", flat=True)
    )
    if digests:
        _tokens_that_work().filter(digest__in=digests).update(
            created=signed_in, expiry=signed_in + knox_settings.TOKEN_TTL
        )


def _token_as_old_as_the_login(
    account: Any, session_key: str
) -> tuple[Any, str] | None:
    """A token whose age counts from the last sign-in of the session, so that a
    login ends at ``KNOX_ABSOLUTE_MAX_AGE`` whatever tokens it had. None for
    one past that age."""
    signed_in = (
        UserSession.objects.filter(session_key=session_key)
        .values_list("created_at", flat=True)
        .first()
    ) or timezone.now()
    if _past_its_age(signed_in):
        return None
    instance, token = AuthToken.objects.create(account)
    AuthToken.objects.filter(pk=instance.pk).update(created=signed_in)
    return instance, token


#: Set on the request by ``token_it_lacks``: the session it gave a token to,
#: and the token.
_GIVEN_TOKEN = "_grooveshop_given_token"


class SessionTokenStrategy(BaseSessionTokenStrategy):
    def lookup_session(self, session_token):
        """The headless API takes only a store customer's session.

        While a former secret key is still accepted, Django gives a session
        that was checked against it a new key when it restores its customer,
        and a new hash that is saved with the answer. It is done and saved
        here, first: a request that reads the customer's sessions would find
        this one with the former hash and give it another key. One that was
        ended meanwhile is no session, as for its next request."""
        session = super().lookup_session(session_token)
        if (
            session is None
            or session.get(BACKEND_SESSION_KEY) == PLATFORM_STAFF_BACKEND_PATH
        ):
            return None
        if (
            settings.SECRET_KEY_FALLBACKS
            and get_session_user(session) is not None
            and session.session_key != session_token
            and not settle(session)
        ):
            return None
        return session

    def token_it_lacks(self, request) -> str | None:
        """A token for *request*'s signed-in session if it has none that is
        there: it was given none, however it was made (allauth gives one when
        the request changed who is signed in, not when it signed the same
        customer in anew), or its own is gone (the customer's limit took the
        oldest) or ran out. Of two answers at once one brings it, and the
        other says nothing.

        The account is read again: a request that set its password still has
        the customer it began with, and its session signs nobody in."""
        session = request.session
        if session.session_key is None:
            return None
        # allauth builds the answer to a passkey twice and sends the second.
        given_to, token = getattr(request, _GIVEN_TOKEN, (None, None))
        if given_to == session.session_key:
            return token
        former = (
            _login_tokens()
            .filter(session_key=session.session_key)
            .values_list("digest", flat=True)
            .first()
        )
        if (
            former is not None
            and _tokens_that_work().filter(digest=former).exists()
        ):
            return None
        account = get_user_model().objects.filter(pk=request.user.pk).first()
        if account is None or not is_auth_hash_of(
            session.get(HASH_SESSION_KEY, ""), account
        ):
            return None
        token = self._token_in_place_of(former, session.session_key, account)
        setattr(request, _GIVEN_TOKEN, (session.session_key, token))
        return token

    @staticmethod
    @transaction.atomic
    def _token_in_place_of(
        former: str | None, session_key: str, account: Any
    ) -> str | None:
        """A new token for a session whose link names *former* (``None``: it
        has no link), unless another answer changed that meanwhile. It takes
        no other login's place."""
        made = _token_as_old_as_the_login(account, session_key)
        if made is None:
            return None
        instance, token = made
        links = _login_tokens().filter(session_key=session_key)
        if former is None:
            links.bulk_create(
                [links.model(session_key=session_key, digest=instance.digest)],
                ignore_conflicts=True,
            )
        else:
            links.filter(digest=former).update(digest=instance.digest)
        if not links.filter(digest=instance.digest).exists():
            instance.delete()
            return None
        return token

    @transaction.atomic
    def create_access_token(self, request):
        """A token for *request*'s session, in place of the one it had. None
        for a login past its age: a changed email address does not renew it."""
        user = request.user
        session_key = self.create_session_token(request)
        limit = knox_settings.TOKEN_LIMIT_PER_USER
        if limit is not None:
            qs = AuthToken.objects.filter(user=user).order_by("created")
            excess = qs.count() - (limit - 1)  # leave room for the new token
            if excess > 0:
                pks = list(qs.values_list("pk", flat=True)[:excess])
                AuthToken.objects.filter(pk__in=pks).delete()
        made = _token_as_old_as_the_login(user, session_key)
        if made is None:
            return None
        instance, token = made
        login_tokens = _login_tokens()
        login_tokens.bulk_create(
            [
                login_tokens.model(
                    session_key=session_key, digest=instance.digest
                )
            ],
            update_conflicts=True,
            unique_fields=["session_key"],
            update_fields=["digest"],
        )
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
