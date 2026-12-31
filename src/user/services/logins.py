"""The logins of a customer, and ending one, or all of them but one.

A login is an allauth session (the storefront's ``X-Session-Token``) with the
API token it was given (Knox, ``Authorization: Bearer``) and the sockets opened
with that token. An AI agent the customer connected holds tokens of its own.
A browser that took push notices belongs to the login that switched them on:
its row keeps the session's key, and it is sent nothing once that session
signs the customer in no longer (``notification.web_push``).

The session is the login: the token works only while its session signs the
customer in, which is looked up on every request (``core.api.tokens``), and an
open socket looks once in a period, before it answers a ping or passes a message
on (``NotificationConsumer``). So nothing here has to run for a token to be
refused; it clears up and tells the sockets sooner (``clear_up``).

A new email address ends every login but the one that changed it
(``email_changed``): whoever held the account under the old address must sign in
again, and the customer who just typed the code from the new mailbox goes on.
That session gets a new API token in place of its old one, on the answer to the
same request (``meta.access_token``, as on a sign-in), and its open sockets stay
open. A password set, changed or reset ends every login, its own included
(``ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE``, ``user.signals``).

**The order of the locks**, for whatever ends, moves or dates a login or gives
it a device:

1. the account (``lock_account``, ``hold_accounts``, ``hold_account_of``), and
   of several accounts the one with the lower id first;
2. the session's API token, then its link to the session (``LoginToken``);
3. the session's row;
4. what names the session by its key: allauth's row of it, the push devices.

For one session a path leaves out what it does not touch and never goes back.
One does not take the account, and touches one session only: an answer that
gives a session a token. Every other one does, before it relies on the key a
session has: the row of a signed-in session gets a new key, or goes, only under
the account's lock (``core.session_store.session_row_changing``). So of two at
once one waits before it holds anything the other asks for.

One path cannot take two accounts in their order: a sign-in as somebody else
that carries a session which signs its own customer in no longer. Django ends
that session as it reads it, before the request says who signs in, so its
customer's account comes first. That can cross only what holds both accounts, or
a second such sign-in the other way round, and PostgreSQL then stops one.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from allauth.core.internal.sessionkit import get_session_user
from allauth.headless import app_settings as headless_settings
from allauth.headless.constants import Client
from allauth.idp.oidc.models import Token as AgentToken
from allauth.usersessions.adapter import get_adapter as get_sessions_adapter
from allauth.usersessions.models import UserSession
from django import db
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY
from django.contrib.sessions.backends.base import SessionBase
from django.db import transaction
from django.db.models import QuerySet
from django.http import HttpRequest
from django_tenants import utils as tenant_utils
from django_tenants.utils import get_public_schema_name
from knox.models import get_token_model

from notification.models import PushSubscription
from tenant import celery as tenant_celery
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from user import tasks
from user.models.account import UserAccount
from user.models.login_token import LoginToken
from user.services.purchase_selection import lock_account

#: Set on the request by ``keep_only_this_login``: the API token its session
#: was just given, for the answer (``renewed_token``).
_RENEWED_TOKEN = "_grooveshop_renewed_token"


def _lock_accounts(pks: Collection[int]) -> None:
    list(
        UserAccount.objects.select_for_update(no_key=True)
        .filter(pk__in=pks)
        .order_by("pk")
        .values_list("pk")
    )


def hold_accounts(sessions: Iterable[UserSession]) -> list[UserSession]:
    """Lock the accounts of *sessions* until the caller's transaction ends.
    Returns those of *sessions* that are still there, read again: under the
    key each has now."""
    sessions = list(sessions)
    _lock_accounts({session.user_id for session in sessions})
    return list(
        UserSession.objects.filter(pk__in=[session.pk for session in sessions])
    )


@transaction.atomic
def hold_account_of(session: SessionBase) -> None:
    """Lock the account that *session* signs in until the caller's transaction
    ends. Staff's is in ``public``, whichever store their session is in."""
    staff = session[BACKEND_SESSION_KEY] == PLATFORM_STAFF_BACKEND_PATH
    with tenant_utils.schema_context(
        get_public_schema_name() if staff else db.connection.schema_name
    ):
        lock_account(int(session[SESSION_KEY]))


@transaction.atomic
def hold_both_accounts(session: SessionBase, user: UserAccount) -> None:
    """Lock *user*'s account and that of the customer *session* signs in, if it
    is another, until the caller's transaction ends."""
    if (
        SESSION_KEY in session
        and session[BACKEND_SESSION_KEY] != PLATFORM_STAFF_BACKEND_PATH
        and (other := int(session[SESSION_KEY])) != user.pk
    ):
        _lock_accounts({other, user.pk})


def end_agent_access(user: UserAccount) -> int:
    """End every AI app *user* connected: its access and refresh tokens, and a
    code not yet traded for them. Returns how many went. Of the issuer whose
    schema is bound: a store's for its customer, ``public`` for the staff."""
    return AgentToken.objects.filter(user=user).delete()[0]


def forget_devices(
    user: UserAccount, *, keep_session: str | None = None
) -> int:
    """Remove the devices that get push notices for *user*, in the store whose
    schema is bound, but those of the login under *keep_session*. Returns how
    many went."""
    devices = PushSubscription.objects.filter(account=user)
    if keep_session is not None:
        devices = devices.exclude(session_key=keep_session)
    return devices.delete()[0]


@transaction.atomic
def end_app_access(user: UserAccount) -> dict[str, int]:
    """End what reaches *user* in an app whatever its login: every API token
    and every push device. Returns what was ended, by kind, for the log."""
    lock_account(user.pk)
    return {
        "api_tokens": get_token_model().objects.filter(user=user).delete()[0],
        "push_devices": forget_devices(user),
    }


def forget_session_devices(session_keys: Collection[str | None]) -> None:
    """Delete the push devices the sessions under *session_keys*, which are
    ending, added. The caller holds their accounts, so a registration has
    committed by now or finds the session gone."""
    # ``public``, where staff sign in, has no table of them.
    if db.connection.schema_name != get_public_schema_name():
        PushSubscription.objects.filter(session_key__in=session_keys).delete()


def clear_up(session_keys: Collection[str | None]) -> None:
    """Delete the API tokens given to the sessions under *session_keys*, which
    are ending, and have the customer's sockets look whether they go on. In
    the caller's transaction, before it takes the sessions' rows."""
    # Staff sessions end through here too, and ``public`` has no customer
    # tokens: only a token's digest leads to the tokens' table.
    digests = list(
        LoginToken.objects.filter(session_key__in=session_keys).values_list(
            "digest", flat=True
        )
    )
    if not digests:
        return
    get_token_model().objects.filter(digest__in=digests).delete()
    # Not from the tokens, which may be gone already (the customer's limit
    # took one) while a socket opened with them is still there.
    user_ids = UserSession.objects.filter(
        session_key__in=session_keys
    ).values_list("user_id", flat=True)
    for user_id in set(user_ids):
        tenant_celery.dispatch_on_commit(tasks.push_force_logout, [user_id, 0])


@transaction.atomic
def end_logins(tokens: QuerySet) -> None:
    """End the logins that these API *tokens* were given to, and delete the
    tokens: a token deleted alone would be replaced at the session's next
    answer. One that no session has is only deleted. Like a sign-out, it
    leaves the AI apps, which belong to the account."""
    digests = list(tokens.values_list("pk", flat=True))
    # One statement: a session may be moving to a new key.
    sessions = UserSession.objects.filter(
        session_key__in=LoginToken.objects.filter(digest__in=digests).values(
            "session_key"
        )
    )
    get_sessions_adapter().end_sessions(sessions)
    get_token_model().objects.filter(pk__in=digests).delete()


@transaction.atomic
def end_other_logins(
    request: HttpRequest | None, user: UserAccount
) -> dict[str, int]:
    """End every session of *user* but *request*'s, the push devices of every
    other login, every API token and agent token. Returns what was ended, by
    kind, for the log."""
    lock_account(user.pk)
    kept = None if request is None else request.session.session_key
    sessions = UserSession.objects.filter(user_id=user.pk)
    if request is not None:
        sessions = sessions.exclude(session_key=kept)
    sessions = list(sessions)
    get_sessions_adapter().end_sessions(sessions)
    return {
        "sessions": len(sessions),
        "api_tokens": get_token_model().objects.filter(user=user).delete()[0],
        "push_devices": forget_devices(user, keep_session=kept),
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
    token. A request of no signed-in storefront session of *user* gets no
    token. Returns what was ended, for the log."""
    own = _is_signed_in_app_session(request, user)
    ended = end_other_logins(request, user)
    if own:
        token = headless_settings.TOKEN_STRATEGY.create_access_token(request)
        setattr(request, _RENEWED_TOKEN, token)
    return ended


def renewed_token(request: HttpRequest) -> str | None:
    """The API token this request gave its session in place of the one it
    had."""
    return getattr(request, _RENEWED_TOKEN, None)
