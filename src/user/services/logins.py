"""The logins of a customer, and ending all of them but one.

A login is an allauth session (the storefront's ``X-Session-Token``) with the
API token it was given (Knox, ``Authorization: Bearer``) and the sockets opened
with that token. An AI agent the customer connected holds tokens of its own.
A browser that took push notices is written to without any login, so ending
the logins removes it too (``end_app_access``). What ends a login and what
adds a device for one take the account's row lock (``lock_account``), so
neither runs past the other; a holder of a session row takes the account
first.

A new email address ends every login but the one that changed it
(``email_changed``): whoever held the account under the old address must sign in
again, and the customer who just typed the code from the new mailbox goes on.
That session gets a new API token in place of its old one, on the answer to the
same request (``meta.access_token``, as on a sign-in), and its open sockets are
told so instead of being closed. A password change or reset ends every login,
its own included (``ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE``, ``user.signals``).
"""

from __future__ import annotations

import time

from allauth.core.internal.sessionkit import get_session_user
from allauth.headless import app_settings as headless_settings
from allauth.headless.constants import Client
from allauth.idp.oidc.models import Token as AgentToken
from allauth.usersessions.adapter import get_adapter as get_sessions_adapter
from allauth.usersessions.models import UserSession
from django.contrib.auth import HASH_SESSION_KEY
from django.db import transaction
from django.http import HttpRequest
from django.utils.crypto import constant_time_compare
from knox.models import AuthToken, get_token_model

from core.api.tokens import is_auth_token_live, session_login
from core.session_store import SessionStore
from notification.models import PushSubscription
from tenant import celery as tenant_celery
from user import tasks
from user.models.account import UserAccount

#: Set on the request by ``keep_only_this_login``: the API token its session
#: was just given, for the answer (``renewed_token``).
_RENEWED_TOKEN = "_grooveshop_renewed_token"


def end_agent_access(user: UserAccount) -> int:
    """End every AI app *user* connected: its access and refresh tokens, and a
    code not yet traded for them. Returns how many went. Of the issuer whose
    schema is bound: a store's for its customer, ``public`` for the staff."""
    return AgentToken.objects.filter(user=user).delete()[0]


def lock_account(user: UserAccount) -> UserAccount | None:
    """Lock *user*'s row until the caller's transaction ends and return it as
    it is now; None when it is gone."""
    return (
        UserAccount.objects.select_for_update(no_key=True)
        .filter(pk=user.pk)
        .first()
    )


def hold_login(user: UserAccount, login: AuthToken | SessionStore) -> bool:
    """Lock *user*'s account (``lock_account``) and say whether *login*, the
    API token or session a request came by, still signs it in. A request is
    authenticated before it gets here, and a password change or a
    deactivation can run in between."""
    account = lock_account(user)
    if account is None or not account.is_active:
        return False
    if isinstance(login, AuthToken):
        return is_auth_token_live(login.user_id, login.digest)
    # The row says the session was not ended, the hash that the password was
    # not changed.
    return login.hold_row() and constant_time_compare(
        login.get(HASH_SESSION_KEY, ""), account.get_session_auth_hash()
    )


def forget_devices(user: UserAccount) -> int:
    """Remove every device that gets push notices for *user*, in the store
    whose schema is bound. Returns how many went."""
    return PushSubscription.objects.filter(account=user).delete()[0]


@transaction.atomic
def end_app_access(user: UserAccount) -> dict[str, int]:
    """End what reaches *user* without a session: every API token and every
    push device. Returns what was ended, by kind, for the log."""
    lock_account(user)
    return {
        "api_tokens": get_token_model().objects.filter(user=user).delete()[0],
        "push_devices": forget_devices(user),
    }


@transaction.atomic
def end_other_logins(
    request: HttpRequest | None, user: UserAccount
) -> dict[str, int]:
    """End every session of *user* but *request*'s, every API token, push
    device and agent token. Returns what was ended, by kind, for the log."""
    # Before the sessions' rows, the order of every holder of both.
    lock_account(user)
    sessions = UserSession.objects.filter(user_id=user.pk)
    if request is not None:
        sessions = sessions.exclude(session_key=request.session.session_key)
    sessions = list(sessions)
    get_sessions_adapter().end_sessions(sessions)
    return {
        "sessions": len(sessions),
        **end_app_access(user),
        "agent_tokens": end_agent_access(user),
    }


def _is_signed_in_app_session(
    request: HttpRequest | None, user: UserAccount
) -> bool:
    """Whether *request* comes from a storefront session signed in as *user*:
    the only caller that holds an API token and can be handed a new one."""
    if request is None:
        return False
    headless = getattr(getattr(request, "allauth", None), "headless", None)
    if getattr(headless, "client", None) != Client.APP:
        return False
    # A visitor's ``pk`` is None. A session the same request has just ended (a
    # password reset) still has its user on the request, not in itself.
    return (
        request.user.pk == user.pk
        and get_session_user(request.session) is not None
    )


def keep_only_this_login(
    request: HttpRequest | None, user: UserAccount
) -> dict[str, int]:
    """End every login of *user* but *request*'s own, which gets a new API
    token, and close the sockets of the others. A request of no signed-in
    storefront session of *user* gets no token. Returns what was ended, for
    the log."""
    kept = renewed = None
    own = _is_signed_in_app_session(request, user)
    if own:
        kept = session_login(request)
    ended = end_other_logins(request, user)
    if own:
        token = headless_settings.TOKEN_STRATEGY.create_access_token(request)
        setattr(request, _RENEWED_TOKEN, token)
        renewed = session_login(request)
    # With no login to spare, the push of any other change.
    spared = [] if kept is None else [kept, renewed]
    tenant_celery.dispatch_on_commit(
        tasks.push_force_logout, [user.pk, time.time(), *spared]
    )
    return ended


def renewed_token(request: HttpRequest) -> str | None:
    """The API token this request gave its session in place of the one it
    had."""
    return getattr(request, _RENEWED_TOKEN, None)
