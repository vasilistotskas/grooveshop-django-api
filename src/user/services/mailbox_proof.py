"""Who an account belongs to once an address of it is proven.

An address is proven when its owner answers a code or a link sent to it
(allauth's ``email_confirmed``). What the proof hands over depends on the
account it lands on:

- **An account that already has a proven address** keeps everything it has.
  The guest orders and newsletter rows placed with the new address follow
  only when the account's own signed-in session added that address and
  proves it now (an address added in the account's settings).
- **An account with no proven address** goes to the mailbox owner. When the
  session that proves it also made the account (its signup), nothing
  changes. Otherwise every way in that existed before the proof ends: the
  password, provider links, authenticators (TOTP, passkeys, recovery codes),
  the other signed-in sessions, API tokens and agent (OAuth) tokens. What
  the proving session used or set itself stays: the provider link it signed
  in with, the password a reset link set. A password it signed in with goes
  too, since a password can be known by more than one person; the owner
  sets a new one. Then the guest data follows.
- **Staff marking an address verified** in the admin proves nothing: no
  change, no guest data.

The ending and the claims run in one transaction; when they fail, the
address goes back to unverified, so the next proof repeats them.

A reset link proves the address it was sent to, so a reset of an account
with no proven address and a single address proves that address
(``on_password_reset``). An address that is not proven never opens an
account that has a proven one: no reset link goes to it and a provider
does not sign in through it (``opens_account``).

The receivers in ``user.signals`` call these functions; the guest claims
themselves are ``order.guest_claim`` and
``user.services.subscription.claim_guest_subscriptions``.
"""

from __future__ import annotations

import logging
import time

from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.authentication import get_authentication_records
from allauth.account.models import EmailAddress
from allauth.idp.oidc.models import Token as AgentToken
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.adapter import get_adapter as get_sessions_adapter
from allauth.usersessions.models import UserSession
from django.contrib.auth.base_user import AbstractBaseUser
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest
from knox.models import get_token_model

from core.utils.email import is_same_mailbox
from order import guest_claim
from tenant.auth_backends import PLATFORM_IDENTITY_ATTR
from tenant.celery import dispatch_on_commit
from user import tasks
from user.models.account import UserAccount
from user.services.subscription import claim_guest_subscriptions

logger = logging.getLogger(__name__)

#: The session's record of what it set up for one account: ``user`` (pk),
#: ``created`` (its signup made the account), ``password`` (it set the
#: password by a reset link), ``added`` (addresses it added, by pk).
_SET_UP_HERE = "grooveshop_set_up_here"


def _record(
    request: HttpRequest | None,
    user: UserAccount,
    *,
    created: bool = False,
    password: bool = False,
    added: int | None = None,
) -> None:
    if request is None or not hasattr(request, "session"):
        return
    record = _set_up_here(request, user)
    addresses: list[int] = list(record.get("added", []))
    if added is not None:
        addresses.append(added)
    request.session[_SET_UP_HERE] = {
        "user": user.pk,
        "created": created or bool(record.get("created")),
        "password": password or bool(record.get("password")),
        "added": addresses,
    }


def _set_up_here(request: HttpRequest | None, user: UserAccount) -> dict:
    if request is None or not hasattr(request, "session"):
        return {}
    record = request.session.get(_SET_UP_HERE) or {}
    return record if record.get("user") == user.pk else {}


def record_signup(request: HttpRequest | None, user: UserAccount) -> None:
    """The session made *user* (``user_signed_up``)."""
    _record(request, user, created=True)


def record_address_added(
    request: HttpRequest | None, address: EmailAddress
) -> None:
    """The account's own signed-in session added *address*
    (``email_added``)."""
    signed_in = _signed_in(request)
    if signed_in is not None and signed_in.pk == address.user_id:
        _record(request, address.user, added=address.pk)


def opens_account(user: AbstractBaseUser, email: str) -> bool:
    """Whether *email* may open *user* (a reset link, a provider's sign-in
    by address): a verified address of it does; an unverified one only
    while the account has no verified address."""
    verified = EmailAddress.objects.filter(user=user, verified=True)
    if not verified.exists():
        return True
    return any(is_same_mailbox(email, row.email) for row in verified)


def on_password_reset(request: HttpRequest | None, user: UserAccount) -> None:
    """A reset link proves the address it went to.

    An account with no proven address and exactly one address had the
    link at that address: allauth's reset token generator adds the user
    record's own address (``sync_user_email_address``) before the link
    is made, so a single address is the one the link went to. Prove it,
    keeping the password this reset set. With more than one, the link's
    address is not known; the account's later proof ends every way in,
    this password too."""
    if request is None:
        return
    addresses = list(EmailAddress.objects.filter(user=user)[:2])
    if len(addresses) != 1 or addresses[0].verified:
        return
    [address] = addresses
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
    signed_in = _signed_in(request)
    if signed_in is not None and (
        getattr(signed_in, PLATFORM_IDENTITY_ATTR, False)
        or signed_in.pk != user.pk
    ):
        # Staff marking the address verified: no proof by its owner.
        return
    set_up = _set_up_here(request, user)
    proven_before = (
        EmailAddress.objects.filter(user=user, verified=True)
        .exclude(pk=address.pk)
        .exists()
    )
    if proven_before and address.pk not in set_up.get("added", []):
        return
    try:
        with transaction.atomic():
            if not proven_before and not set_up.get("created"):
                ended = end_prior_access(
                    user,
                    keep_password=bool(set_up.get("password")),
                    keep_links=_links_signed_in_with(request, user),
                )
                logger.info(
                    "Auth: an address proof took over an unproven account",
                    extra={"user_id": user.pk, **ended},
                )
            guest_claim.claim_guest_orders(user, address.email)
            claim_guest_subscriptions(user, address.email)
    except Exception:
        address.verified = False
        address.save(update_fields=["verified"])
        raise


def _signed_in(request: HttpRequest | None):
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return None
    return user


def _links_signed_in_with(request: HttpRequest | None, user: UserAccount) -> Q:
    """The provider links the request's session signed in with."""
    links = Q(pk__in=[])
    if request is None or not hasattr(request, "session"):
        return links
    for record in get_authentication_records(request, user):
        if record.get("method") == "socialaccount":
            links |= Q(provider=record.get("provider"), uid=record.get("uid"))
    return links


def end_prior_access(
    user: UserAccount,
    *,
    keep_password: bool,
    keep_links: Q,
) -> dict[str, int]:
    """End every way into *user* but the current request's session and what
    the caller keeps. Returns what was ended, by kind, for the log line."""
    password = 0
    if not keep_password and user.has_usable_password():
        user.set_unusable_password()
        user.save(update_fields=["password"])
        password = 1
    social = (
        SocialAccount.objects.filter(user=user).exclude(keep_links).delete()[0]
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
