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
  in with, the password a reset link set. The referral recorded at the
  signup (``loyalty.referrals``) goes, for the one whose code the proving
  request carries: the owner did not make that signup. A password it signed in with goes
  too, since a password can be known by more than one person; the owner
  sets a new one, and the sign-in in progress goes on all the same. Then
  the guest data follows. Apart from this handover, a first sign-in by a
  code sent to an unverified address also removes the password and every
  provider link of an account that has never signed in, and ends its other
  sessions, in its own signup's session too (allauth's
  ``wipe_credentials``).
- **Staff marking an address verified** in the admin proves nothing: no
  change, no guest data. A proof made while the browser is signed into
  another customer's account is a proof all the same, made in a session
  that set up nothing of this account.

The ending and the claims run in the transaction of the request that
proves the address, with allauth's own writes (every customer identity
route that proves one is atomic, ``urls._atomic``; a proof outside a
transaction is refused, its address set back to unverified): when they fail, nothing the request did stays,
the address is still unproven, and the next proof repeats them. An
address verified outside a request proves nothing.

A reset link proves the address it was sent to, so a reset of an account
with no proven address and a single address proves that address
(``on_password_reset``). An address that is not proven never opens an
account that has a proven one: no reset link goes to it and a provider
does not sign in through it, and no sign-in code goes to it
(``opens_account``, ``user.login_code``), at its request and at its use.

The receivers in ``user.signals`` and the provider signup
(``user.adapter.SocialAccountAdapter.save_user``) call these functions; the guest claims
themselves are ``order.guest_claim`` and
``user.services.subscription.claim_guest_subscriptions``.
"""

from __future__ import annotations

import logging
import time
lazy from collections.abc import Iterable

from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.authentication import get_authentication_records
from allauth.account.internal import stagekit
from allauth.account.models import EmailAddress
from allauth.idp.oidc.models import Token as AgentToken
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.adapter import get_adapter as get_sessions_adapter
from allauth.usersessions.models import UserSession
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest
from knox.models import get_token_model

from core.utils.email import is_same_mailbox
from loyalty import referrals
from loyalty.models.referral import Referral
from order import guest_claim
from tenant import celery as tenant_celery
from tenant.auth_backends import PLATFORM_IDENTITY_ATTR
from user import tasks
from user.models.account import UserAccount
from user.services.subscription import claim_guest_subscriptions

logger = logging.getLogger(__name__)

#: The session's record of what it set up for one account: ``user`` (pk),
#: ``created`` (its signup made the account), ``added`` (addresses it
#: added, by pk).
_SET_UP_HERE = "grooveshop_set_up_here"

#: Set on the request by ``on_password_reset`` to the pk of the account
#: whose password this request's reset link just set. It lives on the
#: request, not in the session: the reset can be finished in a browser
#: signed into another account, whose session is not this account's.
_RESET_SET_PASSWORD = "_grooveshop_reset_set_password"


def _record(
    request: HttpRequest | None,
    user: UserAccount,
    *,
    created: bool = False,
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


def opens_account(user: UserAccount, email: str) -> bool:
    """Whether *email* may open *user* (a reset link, a provider's sign-in
    by address, a sign-in code when it is asked for and when it is used): a
    verified address of it does; an unverified address of it (a row, or the
    account's own email field, where allauth also finds accounts) only while
    the account has no verified address. An address the account no longer
    has opens nothing."""
    rows = list(EmailAddress.objects.filter(user=user))
    verified = [row.email for row in rows if row.verified]
    if verified:
        return any(is_same_mailbox(email, held) for held in verified)
    held = [row.email for row in rows]
    if user.email:
        held.append(user.email)
    return any(is_same_mailbox(email, address) for address in held)


def claim_on_signup(user: UserAccount) -> None:
    """Hand a new account the guest data of the addresses it signed up
    with verified: a provider's signup, whose addresses arrive verified
    and are followed by no proof. Runs in the transaction that saves the
    account (``user.adapter.SocialAccountAdapter.save_user``)."""
    for address in EmailAddress.objects.filter(user=user, verified=True):
        guest_claim.claim_guest_orders(user, address.email)
        claim_guest_subscriptions(user, address.email)


def first_it_opens(
    users: Iterable[UserAccount], email: str
) -> UserAccount | None:
    """The first of *users*, the accounts allauth finds for a sign-in by
    *email*, that *email* may open (``opens_account``). None when it opens
    none of them: the sign-in goes on as one for an address no account
    holds."""
    refused = None
    for user in users:
        if opens_account(user, email):
            return user
        refused = user
    if refused is not None:
        logger.info(
            "Sign-in by address refused: unverified on account",
            extra={"user_id": refused.pk},
        )
    return None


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
    setattr(request, _RESET_SET_PASSWORD, user.pk)
    get_account_adapter(request).confirm_email(request, address)


def on_address_verified(
    request: HttpRequest | None, address: EmailAddress
) -> None:
    """Hand the guest data of a just-proven *address* to its account, after
    ending the earlier ways in when the account had no proven address."""
    if not address.verified or request is None:
        # Verified outside a request (a command, a data fix): no mailbox
        # owner proved anything.
        return
    user = address.user
    signed_in = _signed_in(request)
    if getattr(signed_in, PLATFORM_IDENTITY_ATTR, False):
        # Staff marking the address verified: no proof by its owner. Staff
        # are platform identities on every schema; a signed-in customer of
        # another account is not staff, and a proof made in that session
        # keeps nothing this account had (its record and its sign-in
        # records are that other account's).
        return
    if not transaction.get_connection().in_atomic_block:
        # allauth saved the address verified before it sent the signal, and
        # with no transaction that save has committed: set it back, so the
        # address stays unproven and its next proof repeats the handover.
        EmailAddress.objects.filter(pk=address.pk).update(verified=False)
        raise ImproperlyConfigured(
            "An address proof runs in the transaction of the request that "
            "verified it (urls._atomic), or a failure would leave the "
            "address proven with its handover undone"
        )
    set_up = _set_up_here(request, user)
    proven_before = (
        EmailAddress.objects.filter(user=user, verified=True)
        .exclude(pk=address.pk)
        .exists()
    )
    if proven_before and address.pk not in set_up.get("added", []):
        return
    if not proven_before and not set_up.get("created"):
        # Both are read before anything changes. allauth drops a sign-in in
        # progress whose password is no longer the one it started with, and
        # dropping it also forgets what the session signed in with: a reset
        # link finishing such a sign-in has already changed the password.
        keep_links = _links_signed_in_with(request, user)
        pending = stagekit.unstash_login(request, peek=True)
        ended = end_prior_access(
            user,
            keep_password=(
                getattr(request, _RESET_SET_PASSWORD, None) == user.pk
            ),
            keep_links=keep_links,
        )
        # One started by a code for an address no account has names no user.
        if pending is not None and pending.user == user:
            # This request's own sign-in is the one proving the address:
            # it goes on, under the password as it now stands.
            pending.user = user
            stagekit.stash_login(request, pending)
        logger.info(
            "Auth: an address proof took over an unproven account",
            extra={"user_id": user.pk, **ended},
        )
        # Whoever signed up with the owner's address chose who "invited"
        # them. The owner's own code, if this request carries one, is the
        # one that counts: a friend may sign up in one browser and open the
        # email in another.
        Referral.objects.filter(friend=user).delete()
        referrals.record_from_request(request, user)
    guest_claim.claim_guest_orders(user, address.email)
    claim_guest_subscriptions(user, address.email)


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
    tenant_celery.dispatch_on_commit(
        tasks.push_force_logout, [user.pk, time.time()]
    )
    return {
        "password": password,
        "social_accounts": social,
        "authenticators": authenticators,
        "sessions": len(sessions),
        "api_tokens": api_tokens,
        "agent_tokens": agent_tokens,
    }
