"""allauth's phone number route, which no store uses and allauth mounts
whenever it manages accounts.

Its view reads ``self.user``, which it sets for a customer and for a visitor's
GET and POST alone: any other method of a visitor answered 500. Such a request
gets the refusal ``ManageEmailView`` gives a visitor. Mounted in ``urls`` ahead
of allauth's own, whose paths stay in ``allauth-schema.yml``.
"""

from __future__ import annotations

from allauth.headless.account.views import ManagePhoneView
from allauth.headless.base.response import AuthenticationResponse
from django.http import HttpRequest, HttpResponseBase


class StoreManagePhoneView(ManagePhoneView):
    def dispatch(
        self, request: HttpRequest, *args, **kwargs
    ) -> HttpResponseBase:
        if not request.user.is_authenticated and request.method not in (
            "GET",
            "POST",
        ):
            return AuthenticationResponse(request)
        return super().dispatch(request, *args, **kwargs)
