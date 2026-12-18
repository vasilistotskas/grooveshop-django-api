"""Whether a request created the account it signs in.

allauth's headless answer to a sign-in that created the account (an
automatic social signup, a finished provider signup, a passkey signup, an
email signup) looks the same as one to a sign-in of an existing account,
so the storefront could not tell a GA4 ``sign_up`` from a ``login``
(storefront#664). The ``user_signed_up`` receiver marks the request
(``user.signals.mark_request_signed_up``), and
``tenant.allauth_adapter.TenantHeadlessAdapter.populate_response_meta``
answers it as ``meta.signed_up``.
"""

from __future__ import annotations

from django.http import HttpRequest

_SIGNED_UP = "_grooveshop_signed_up"


def mark_signed_up(request: HttpRequest) -> None:
    setattr(request, _SIGNED_UP, True)


def signed_up(request: HttpRequest) -> bool:
    return getattr(request, _SIGNED_UP, False) is True
