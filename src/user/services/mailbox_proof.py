"""Who an account belongs to once an address of it is proven.

An address is proven when its owner answers a code or a link sent to it
(allauth's ``email_confirmed``). What the proof hands over depends on the
account it lands on:

- **An account that already has a proven address** keeps everything it has.
  The new address joins it, and the guest orders and newsletter rows placed
  with that address follow only when the account's own signed-in session
  proved it (adding an address in the account's settings). A proof made
  while signing in leaves the guest data where it is.
- **An account with no proven address** goes to the mailbox owner. When the
  session that proves it also made the account (its signup), nothing
  changes. Otherwise every way in that existed before the proof ends: the
  password, provider links, authenticators (TOTP, passkeys, recovery codes),
  the other signed-in sessions, API tokens and agent (OAuth) tokens. What
  the proving session set up itself stays: the password it set by a reset
  link, the provider link it connected. Then the guest data follows.

A reset link proves the address it was sent to, so a reset of an account
with no proven address and a single address proves that address
(``on_password_reset``).

The receivers in ``user.signals`` call these functions; the guest claims
themselves are ``order.guest_claim`` and
``user.services.subscription.claim_guest_subscriptions``.
"""

from __future__ import annotations

import logging
import time

from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.models import EmailAddress
from allauth.idp.oidc.models import Token as AgentToken
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.adapter import get_adapter as get_sessions_adapter
from allauth.usersessions.models import UserSession
from django.http import HttpRequest
from knox.models import get_token_model

from core.utils.email import is_same_mailbox
from order import guest_claim
from tenant.celery import dispatch_on_commit
from user import tasks
from user.models.account import UserAccount
from user.services.subscription import claim_guest_subscriptions

logger = logging.getLogger(__name__)

#: The session's record of what it set up for an account: ``user`` (pk),
#: ``created`` (its signup made the account), ``password`` (it set the
#: password by a reset link), ``social`` (provider links it connected).
_SET_UP_HERE = "grooveshop_set_up_here"


def _record(
    request: HttpRequest | None,
    user: UserAccount,
    *,
    created: bool = False,
    password: bool = False,
    social: int | None = None,
) -> None:
    if request is None or not hasattr(request, "session"):
        return
    record = _set_up_here(request, user)
    links: list[int] = list(record.get("social", []))
    if social is not None:
        links.append(social)
    request.session[_SET_UP_HERE] = {
        "user": user.pk,
        "created": created or bool(record.get("created")),
        "password": password or bool(record.get("password")),
        "social": links,
    }


def _set_up_here(request: HttpRequest | None, user: UserAccount) -> dict:
    if request is None or not hasattr(request, "session"):
        return {}
    record = request.session.get(_SET_UP_HERE) or {}
    return record if record.get("user") == user.pk else {}


def record_signup(request: HttpRequest | None, user: UserAccount) -> None:
    """The session made *user* (``user_signed_up``)."""
    _record(request, user, created=True)


def record_provider_link(
    request: HttpRequest | None, account: SocialAccount
) -> None:
    """The session connected a provider link (``social_account_added``)."""
    _record(request, account.user, social=account.pk)


def on_password_reset(request: HttpRequest | None, user: UserAccount) -> None:
    """A reset link proves the address it went to.

    For an account with no proven address and exactly one address, the
    one the user record names, that is the address the link went to:
    prove it, keeping the password this reset set. With more than one, the
    link's address is not known; the account's later proof ends every way
    in, this password too."""
    if request is None:
        return
    addresses = list(EmailAddress.objects.filter(user=user)[:2])
    if len(addresses) != 1 or addresses[0].verified:
        return
    [address] = addresses
    if not is_same_mailbox(user.email, address.email):
        return
    _record(request, user, password=True)
    get_account_adapter(request).confirm_email(request, address)


def on_address_verified(
    request: HttpRequest | None, address: EmailAddress
) -> None:
    """Hand the guest data of a just-proven *address* to its account, after
    ending the earlier ways in when the account had no proven address."""
    if not address.verified:
        return
    user = address.user
    signed_in = getattr(request, "user", None)
    if (
        signed_in is not None
        and signed_in.is_authenticated
        and signed_in.pk != user.pk
    ):
        # Staff marking the address verified: no proof by its owner.
        return
    proven_before = (
        EmailAddress.objects.filter(user=user, verified=True)
        .exclude(pk=address.pk)
        .exists()
    )
    if proven_before:
        if signed_in is None or not signed_in.is_authenticated:
            return
    else:
        set_up = _set_up_here(request, user)
        if not set_up.get("created"):
            ended = end_prior_access(
                user,
                keep_password=bool(set_up.get("password")),
                keep_social=set_up.get("social", []),
            )
            logger.info(
                "Auth: an address proof took over an unproven account",
                extra={"user_id": user.pk, **ended},
            )
    guest_claim.claim_guest_orders(user, address.email)
    claim_guest_subscriptions(user, address.email)


def end_prior_access(
    user: UserAccount,
    *,
    keep_password: bool,
    keep_social: list[int],
) -> dict[str, int]:
    """End every way into *user* but the current request's session and what
    the caller keeps. Returns what was ended, by kind, for the log line."""
    password = 0
    if not keep_password and user.has_usable_password():
        user.set_unusable_password()
        user.save(update_fields=["password"])
        password = 1
    social = (
        SocialAccount.objects.filter(user=user)
        .exclude(pk__in=keep_social)
        .delete()[0]
    )
    authenticators = Authenticator.objects.filter(user=user).delete()[0]
    sessions = [
        session
        for session in UserSession.objects.filter(user_id=user.pk)
        if not session.is_current()
    ]
    get_sessions_adapter().end_sessions(sessions)
    api_tokens = get_token_model().objects.filter(user=user).delete()[0]
    agent_tokens = AgentToken.objects.filter(user=user).delete()[0]
    dispatch_on_commit(tasks.push_force_logout, [user.pk, time.time()])
    return {
        "password": password,
        "social_accounts": social,
        "authenticators": authenticators,
        "sessions": len(sessions),
        "api_tokens": api_tokens,
        "agent_tokens": agent_tokens,
    }
