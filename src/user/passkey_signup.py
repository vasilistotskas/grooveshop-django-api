"""The passkey sign-up, finished (``PUT``) with none pending.

allauth builds the request's form before it looks for the pending sign-up, and
the form needs that sign-up's user: with none pending, the call answered 500.
Here it gets the 409 allauth's own ``put`` means it to have. Mounted in
``urls`` ahead of allauth's own.
"""

from __future__ import annotations

from allauth.headless.mfa.inputs import CreateWebAuthnInput
from allauth.headless.mfa.views import SignupWebAuthnView
from django.http import HttpRequest, HttpResponseBase

from user.signup_views import StoreSignupWebAuthnInput


class StoreSignupWebAuthnView(SignupWebAuthnView):
    input_class = {
        "POST": StoreSignupWebAuthnInput,
        "PUT": CreateWebAuthnInput,
    }

    def handle(self, request: HttpRequest, *args, **kwargs) -> HttpResponseBase:
        if request.method == "PUT" and (refusal := self._require_stage()):
            return refusal
        return super().handle(request, *args, **kwargs)
