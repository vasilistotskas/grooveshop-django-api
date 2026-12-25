"""allauth's phone number route, which no store uses and allauth mounts
whenever it manages accounts.

Its view asks the account adapter for the customer's phone number, which ours
does not keep, and reads a ``self.user`` it sets for a customer and for a
visitor's GET and POST alone. Every request of a signed-in customer and any
other method of a visitor answered 500. A customer is refused, and a visitor
gets the refusal ``ManageEmailView`` gives them. Mounted in ``urls`` ahead of
allauth's own, whose paths stay in ``allauth-schema.yml``.
"""

from __future__ import annotations

from allauth.headless.account.views import ManagePhoneView
from allauth.headless.base.response import (
    AuthenticationResponse,
    ForbiddenResponse,
)
from django.http import HttpRequest, HttpResponseBase


class StoreManagePhoneView(ManagePhoneView):
    def dispatch(
        self, request: HttpRequest, *args, **kwargs
    ) -> HttpResponseBase:
        if request.user.is_authenticated:
            return ForbiddenResponse(request)
        if request.method not in ("GET", "POST"):
            return AuthenticationResponse(request)
        return super().dispatch(request, *args, **kwargs)
