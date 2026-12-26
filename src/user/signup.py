"""Whether an answer is the first sign-in of an account this session made.

allauth's headless answer to a sign-in that created the account (an
automatic social signup, a finished provider signup, a passkey signup, an
email signup once its address is verified) looks the same as one to a
sign-in of an existing account, so the storefront could not tell a GA4
``sign_up`` from a ``login`` (storefront#664).

The ``user_signed_up`` receiver (``user.signals.mark_session_signed_up``)
keeps the new account's id in the session, and
``tenant.allauth_adapter.TenantHeadlessAdapter.populate_response_meta``
answers ``meta.signed_up`` once, on the first answer of that session in
which that account is signed in, and drops the mark.

With it goes ``meta.signed_up_event_id``, when the sign-up was reported to Meta:
the id of the server's event (``meta_capi.signals``). The storefront's pixel sends
its own under that id and keeps none itself, so Meta counts the two once however
the browser came to this answer.

Never on the answer to a sign-up that needs a code: its account is made when
the code is entered (``user.kept_signup``), and that answer carries the mark.
The mark rides the session, so the browser
redirect flow of a provider signup, which creates the account in the
callback and answers with a redirect, reports it on the next answer.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.contrib.auth.base_user import AbstractBaseUser
from django.http import HttpRequest

_SIGNED_UP = "grooveshop_signed_up_user"
#: The account and the id: the receivers of ``user_signed_up`` run in no set
#: order, and an id is only ever told of its own account.
_REPORTED_TO_META = "grooveshop_signed_up_meta_event"
#: On the request that took the mark. allauth can build more than one answer to
#: a request (the end of a passkey sign-up) and send the last.
_TAKEN = "_grooveshop_signed_up"


@dataclass(frozen=True, slots=True)
class SignedUp:
    meta_event_id: str | None


def mark_signed_up(request: HttpRequest, user: AbstractBaseUser) -> None:
    request.session[_SIGNED_UP] = user.pk


def mark_reported_to_meta(
    request: HttpRequest, user: AbstractBaseUser, event_id: str
) -> None:
    request.session[_REPORTED_TO_META] = [user.pk, event_id]


def take_signed_up(request: HttpRequest) -> SignedUp | None:
    """The sign-up, for every answer built to the first request, in the session
    that made it, in which the account it made is signed in; the mark goes with
    it. A request with nobody signed in leaves the mark; one with another
    account signed in drops it unreported."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return None
    if _SIGNED_UP in request.session:
        setattr(request, _TAKEN, _take(request, user))
    return getattr(request, _TAKEN, None)


def _take(request: HttpRequest, user: AbstractBaseUser) -> SignedUp | None:
    signed_up = request.session.pop(_SIGNED_UP)
    reported, event_id = request.session.pop(_REPORTED_TO_META, (None, None))
    if signed_up != user.pk:
        return None
    return SignedUp(meta_event_id=event_id if reported == user.pk else None)
