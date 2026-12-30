"""The logins of a customer, and ending one, or all of them but one.

A login is an allauth session (the storefront's ``X-Session-Token``) with the
API token it was given (Knox, ``Authorization: Bearer``) and the sockets opened
with that token. An AI agent the customer connected holds tokens of its own.

A session that ends takes its API token and its sockets with it
(``end_api_access``), whichever way it ends: ended from another or with all of
them (``user.adapter.UserSessionsAdapter``), or signed out
(``user_logged_out``, ``user.signals``). The AI agents stay: the customer
connected them to the account, not to a browser.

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
from collections.abc import Collection

from allauth.core.internal.sessionkit import get_session_user
from allauth.headless import app_settings as headless_settings
from allauth.headless.constants import Client
from allauth.idp.oidc.models import Token as AgentToken
from allauth.usersessions.models import UserSession
from django.contrib.sessions.models import Session
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest
from django.utils import timezone
from knox.models import get_token_model

from core.api.tokens import session_login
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


def end_other_logins(
    request: HttpRequest | None, user: UserAccount
) -> dict[str, int]:
    """End every session of *user* but *request*'s, every API token and every
    agent token. Returns what was ended, by kind, for the log."""
    sessions = UserSession.objects.filter(user_id=user.pk)
    if request is not None:
        sessions = sessions.exclude(session_key=request.session.session_key)
    sessions = list(sessions)
    # Not through the sessions adapter, which looks up what each one was
    # given: every token goes here, and the callers close the sockets.
    for session in sessions:
        session.end()
    return {
        "sessions": len(sessions),
        "api_tokens": get_token_model().objects.filter(user=user).delete()[0],
        "agent_tokens": end_agent_access(user),
    }


@transaction.atomic
def end_api_access(user_id: int, session_keys: Collection[str]) -> None:
    """End the API tokens that the sessions under *session_keys*, all of one
    customer, were given, and close the sockets of those logins alone. Call it
    before the sessions go: one that is gone took its own with it.

    A session names its token (``session_login``). For one that names none,
    the tokens go that no other live session of the customer names.

    Three reads and a delete, however many sessions there are. The first locks
    allauth's rows of these sessions, which each request of a session updates
    before anything else: a session signing out by itself goes first, and is
    gone for the reads after it. The tokens are read before the sessions, so a
    token that a sign-in commits in between, with its session, is not among
    them.
    """
    known = UserSession.objects.filter(user_id=user_id)
    list(
        known.filter(session_key__in=session_keys)
        .select_for_update()
        .order_by("pk")
        .values_list("pk")
    )
    tokens = get_token_model().objects.filter(user_id=user_id)
    digests = set(tokens.values_list("digest", flat=True))
    rows = Session.objects.filter(
        Q(session_key__in=session_keys)
        | Q(
            session_key__in=known.values("session_key"),
            expire_date__gt=timezone.now(),
        )
    )
    ending: set[str | None] = set()
    others: set[str | None] = set()
    for row in rows:
        side = ending if row.session_key in session_keys else others
        side.add(session_login(row.get_decoded()))
    ended = {login for login in ending if login is not None}
    if None in ending:
        ended |= digests - others
    tokens.filter(digest__in=ended).delete()
    if ended:
        # The named ones too whose token had run out: a socket outlives it.
        tenant_celery.dispatch_on_commit(
            tasks.push_login_ended, [user_id, sorted(ended)]
        )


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
    own = request if _is_signed_in_app_session(request, user) else None
    if own is not None:
        kept = session_login(own.session)
    ended = end_other_logins(request, user)
    if own is not None:
        token = headless_settings.TOKEN_STRATEGY.create_access_token(own)
        setattr(own, _RENEWED_TOKEN, token)
        renewed = session_login(own.session)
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
