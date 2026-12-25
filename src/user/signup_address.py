"""The address of a sign-up, corrected while its code is pending.

It works like a signed-in customer's change of address. Any address is taken and
answered with that address, not yet verified, and the code page shows it. A free
one gets the code. One that has an account gets a mail that says so, and no code
of this sign-up opens it. The number of corrections, the wait between two mails
to one address and the calls a minute are allauth's.

allauth corrects the address of an account that exists. A sign-up that began
with an address that has one made none; it was kept (``user.kept_signup``), and
its account is made here, under the first free address.
"""

from __future__ import annotations

from types import SimpleNamespace

from allauth.account import app_settings
from allauth.account.internal.flows.email_verification_by_code import (
    EmailVerificationProcess,
)
from allauth.account.internal.userkit import user_id_to_str
from allauth.account.models import EmailAddress
from allauth.account.views import ConfirmEmailVerificationCodeView
from allauth.core import ratelimit
from allauth.headless.account.response import EmailAddressesResponse
from allauth.headless.account.views import ManageEmailView
from allauth.headless.base.response import ConflictResponse
from allauth.headless.base.views import APIView
from django.http import HttpRequest, HttpResponse, HttpResponseBase

from user import kept_signup


class SignupEmailProcess(EmailVerificationProcess):
    """allauth's pending code, whose address can also be corrected while the
    sign-up it belongs to is only kept."""

    @classmethod
    def of(cls, process: EmailVerificationProcess) -> SignupEmailProcess:
        return cls(request=process.request, state=process.state)

    @property
    def _kept(self) -> dict | None:
        """The kept sign-up, until its account is made."""
        return self.state.get(kept_signup.KEPT_SIGNUP)

    @property
    def can_change(self) -> bool:
        if self._kept is None:
            return super().can_change
        return not self.is_change_quota_reached(
            app_settings.EMAIL_VERIFICATION_MAX_CHANGE_COUNT
        ) and kept_signup.can_be_made(self._kept)

    def change_to(self, email: str, account_already_exists: bool) -> None:
        kept = self._kept
        if kept is None or account_already_exists:
            super().change_to(email, account_already_exists)
            return
        # A mail refused by its limit raises: the state goes back to what it
        # was, and the account with the request's transaction.
        with self.state_transaction():
            made = kept_signup.make_account(self.request, kept, email)
            del self.state[kept_signup.KEPT_SIGNUP]
            self.state["user_id"] = user_id_to_str(made.user)
            super().change_to(email, account_already_exists)
        made.announce()


class SignupAddressView(ManageEmailView):
    """``POST .../account/email`` of a visitor whose sign-up waits for its
    code. Everything else, a signed-in customer's calls included, is
    allauth's."""

    def dispatch(
        self, request: HttpRequest, *args, **kwargs
    ) -> HttpResponseBase:
        if request.user.is_authenticated or request.method != "POST":
            return super().dispatch(request, *args, **kwargs)
        process = EmailVerificationProcess.resume(request)
        if process is None:
            return ConflictResponse(request)
        self.verification_stage_process = SignupEmailProcess.of(process)
        if not self.verification_stage_process.can_change:
            return ConflictResponse(request)
        # allauth counts these calls by customer; a sign-up is one session,
        # with an account yet or not.
        refusal = ratelimit.consume_or_429(
            request,
            action="manage_email",
            user=SimpleNamespace(pk=f"sign-up:{request.session.session_key}"),
        )
        return refusal or APIView.dispatch(self, request, *args, **kwargs)

    def _respond_email_list(self) -> EmailAddressesResponse:
        if self.verification_stage_process is None:
            return super()._respond_email_list()
        return EmailAddressesResponse(
            self.request,
            [EmailAddress(email=self.verification_stage_process.email.lower())],
        )


class SignupAddressPage(ConfirmEmailVerificationCodeView):
    """allauth's code page, with its form for another address."""

    def get(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        self._correct_a_kept_one_too()
        return super().get(request, *args, **kwargs)

    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        self._correct_a_kept_one_too()
        return super().post(request, *args, **kwargs)

    def _correct_a_kept_one_too(self) -> None:
        # allauth's ``dispatch`` goes on to these with a pending code only.
        assert self._process is not None
        self._process = SignupEmailProcess.of(self._process)
