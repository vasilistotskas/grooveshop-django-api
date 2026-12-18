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

Never on the answer to the sign-up request itself: with
``ACCOUNT_PREVENT_ENUMERATION`` (allauth's default, on here) a sign-up with
an address that already has an account answers exactly like a real one
(``allauth.account.internal.flows.signup.prevent_enumeration``), and a mark
there would tell the two apart. A signed-in answer means the person has
verified the address or come through the provider, so it tells nothing
they do not already know. The mark rides the session, so the browser
redirect flow of a provider signup, which creates the account in the
callback and answers with a redirect, reports it on the next answer.
"""

from __future__ import annotations

from django.contrib.auth.base_user import AbstractBaseUser
from django.http import HttpRequest

_SIGNED_UP = "grooveshop_signed_up_user"


def mark_signed_up(request: HttpRequest, user: AbstractBaseUser) -> None:
    request.session[_SIGNED_UP] = user.pk


def take_signed_up(request: HttpRequest) -> bool:
    """True on the first answer, in the session that made it, in which the
    account it made is signed in; the mark goes with it. An answer with
    nobody signed in leaves the mark; one with another account signed in
    drops it unreported."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return False
    if _SIGNED_UP not in request.session:
        return False
    return request.session.pop(_SIGNED_UP) == user.pk
