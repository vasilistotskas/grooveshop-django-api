"""The forms and views of a kept sign-up (``user.kept_signup``): the sign-up
itself, its code entered, sent again, and its address corrected.

Each view takes the sign-up the session has kept. With none, it is allauth's
own, for an account that exists: a customer who adds an address, or signs in
with one they have yet to prove. The views are mounted in ``urls`` ahead of
allauth's.

An address is corrected as a signed-in customer changes theirs: any address is
taken and answered with that address, not yet verified. The number of
corrections, the wait between two mails to one address and the calls a minute
are allauth's.
"""

from __future__ import annotations

from types import SimpleNamespace

from allauth.account import app_settings
from allauth.account.adapter import get_adapter
from allauth.account.forms import BaseSignupForm, SignupForm
from allauth.account.internal.flows.email_verification_by_code import (
    EmailVerificationProcess,
)
from allauth.account.internal.flows.manage_email import email_already_exists
from allauth.account.models import EmailAddress
from allauth.account.stages import EmailVerificationStage, LoginStageController
from allauth.account.views import ConfirmEmailVerificationCodeView
from allauth.core import ratelimit
from allauth.headless.account.inputs import SignupInput, VerifyEmailInput
from allauth.headless.account.response import EmailAddressesResponse
from allauth.headless.account.views import (
    ManageEmailView,
    ResendEmailVerificationCodeView,
    SignupView,
    VerifyEmailView,
)
from allauth.headless.base.response import (
    AuthenticationResponse,
    ConflictResponse,
)
from allauth.headless.base.views import APIView
from allauth.headless.internal.restkit.response import APIResponse
from allauth.headless.mfa.inputs import SignupWebAuthnInput
from allauth.headless.socialaccount.inputs import (
    SignupInput as ProviderSignupInput,
)
from allauth.headless.socialaccount.views import (
    ProviderSignupView,
    ProviderTokenView,
)
from allauth.socialaccount.forms import SignupForm as ProviderSignupForm
from django import urls
from django.contrib import messages
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBase,
    HttpResponseRedirect,
)
from django.views.generic.edit import FormView
from rest_framework import status

from user import kept_signup
from user.code_attempts import PROVE_ADDRESS, CodeAttempts
from user.counted_codes import CountedCodeMixin, CountedCodePageMixin
from user.kept_signup import KeptSignup, SignupEnded


class KeepsSignupMixin(BaseSignupForm):
    """A sign-up form that keeps the sign-up in place of making its account."""

    def try_save(self, request: HttpRequest):
        honeypot = app_settings.SIGNUP_FORM_HONEYPOT_FIELD
        if not kept_signup.needs_code() or self.cleaned_data.get(honeypot):
            return super().try_save(request)
        return None, kept_signup.begin(
            request,
            email=self.cleaned_data["email"],
            form=self,
            sociallogin=getattr(self, "sociallogin", None),
        )


class StoreSignupPageForm(KeepsSignupMixin, SignupForm):
    """allauth's page, with a password or a passkey (``ACCOUNT_FORMS``)."""


class StoreProviderSignupPageForm(KeepsSignupMixin, ProviderSignupForm):
    """allauth's page after a provider (``SOCIALACCOUNT_FORMS``)."""


class StoreSignupInput(KeepsSignupMixin, SignupInput):
    pass


class StoreSignupWebAuthnInput(KeepsSignupMixin, SignupWebAuthnInput):
    by_passkey = True


class StoreProviderSignupInput(KeepsSignupMixin, ProviderSignupInput):
    pass


class StoreSignupView(SignupView):
    input_class = {"POST": StoreSignupInput}


class StoreProviderSignupView(ProviderSignupView):
    input_class = StoreProviderSignupInput


class StoreProviderTokenView(ProviderTokenView):
    """The adapter keeps a provider's sign-up that needs no form, and ends one
    that turned out to be a sign-in (``user.adapter``)."""

    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        try:
            return super().post(request, *args, **kwargs)
        except SignupEnded:
            return AuthenticationResponse(request)


class StoreVerifyEmailInput(VerifyEmailInput):
    def clean_key(self) -> str:
        key = super().clean_key()
        if isinstance(self.process, KeptSignup):
            # The code was right. Another sign-up may have made an account
            # with the address since it was mailed.
            email_already_exists(self.process.email, always_raise=True)
        return key


class SignupCodeView(CountedCodeMixin, VerifyEmailView):
    """Every code that proves an address is entered here: a kept sign-up's, an
    unproven account's, a new address of a signed-in customer's."""

    input_class = StoreVerifyEmailInput
    code_purpose = PROVE_ADDRESS

    def handle(self, request: HttpRequest, *args, **kwargs) -> HttpResponseBase:
        signup = KeptSignup.resume(request)
        if signup is None:
            return super().handle(request, *args, **kwargs)
        self.stage = LoginStageController.enter(
            request, EmailVerificationStage.key
        )
        if self.stage is None:
            return ConflictResponse(request)
        self.process = signup
        return APIView.handle(self, request, *args, **kwargs)

    def get(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        """allauth answers whether the code of a header is right."""
        attempts = self._attempts()
        if not attempts.take():
            return attempts.response(request)
        response = super().get(request, *args, **kwargs)
        if response.status_code == status.HTTP_200_OK:
            attempts.give_back()
        return response

    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if isinstance(self.process, KeptSignup):
            if not self.process.make_account():
                return ConflictResponse(request)
            self.process = EmailVerificationProcess.resume(request)
            self.stage = LoginStageController.enter(
                request, EmailVerificationStage.key
            )
        return super().post(request, *args, **kwargs)


class SignupResendView(ResendEmailVerificationCodeView):
    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        signup = KeptSignup.resume(request)
        if signup is None:
            if pending := EmailVerificationProcess.resume(request):
                CodeAttempts(PROVE_ADDRESS, pending.email).refuse_if_used_up(
                    request
                )
            return super().post(request, *args, **kwargs)
        if not signup.can_resend:
            return ConflictResponse(request)
        signup.resend()
        return APIResponse(request)


class SignupAddressView(ManageEmailView):
    def dispatch(
        self, request: HttpRequest, *args, **kwargs
    ) -> HttpResponseBase:
        signup = None
        if request.method == "POST":
            signup = KeptSignup.resume(request)
        if signup is None:
            return super().dispatch(request, *args, **kwargs)
        if not signup.can_change:
            return ConflictResponse(request)
        self.verification_stage_process = signup
        # allauth counts these calls by customer; a kept sign-up is a session.
        refusal = ratelimit.consume_or_429(
            request,
            action="manage_email",
            user=SimpleNamespace(pk=f"sign-up:{request.session.session_key}"),
        )
        return refusal or APIView.dispatch(self, request, *args, **kwargs)

    def _respond_email_list(self) -> EmailAddressesResponse:
        process = self.verification_stage_process
        if process is None:
            return super()._respond_email_list()
        return EmailAddressesResponse(
            self.request, [EmailAddress(email=process.email.lower())]
        )


class SignupCodePage(CountedCodePageMixin, ConfirmEmailVerificationCodeView):
    """allauth's code page, with its forms for a new code and for another
    address."""

    code_purpose = PROVE_ADDRESS

    def dispatch(
        self, request: HttpRequest, *args, **kwargs
    ) -> HttpResponseBase:
        signup = KeptSignup.resume(request)
        stage = LoginStageController.enter(request, EmailVerificationStage.key)
        if signup is None or stage is None:
            return super().dispatch(request, *args, **kwargs)
        self.stage = stage
        self._process = signup
        return FormView.dispatch(self, request, *args, **kwargs)

    def _verify_form_valid(self, form) -> HttpResponse:
        if isinstance(self._process, KeptSignup):
            if not self._process.make_account():
                get_adapter(self.request).add_message(
                    self.request,
                    messages.ERROR,
                    "account/messages/process_expired.txt",
                )
                return HttpResponseRedirect(urls.reverse("account_login"))
            self._process = EmailVerificationProcess.resume(self.request)
            self.stage = LoginStageController.enter(
                self.request, EmailVerificationStage.key
            )
        return super()._verify_form_valid(form)
