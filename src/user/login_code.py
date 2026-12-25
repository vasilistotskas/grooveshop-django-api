"""A sign-in code goes only to an address that may open the account.

allauth picks the account a code signs into by any of its addresses, an
unverified one too (``RequestLoginCodeForm.clean_email``), and the code
then proves that address and signs the visitor in. An address someone only
added to an account that has a verified one must not open it, as no reset
link (``user.adapter.UserAccountAdapter.send_password_reset_mail``) and no
provider's sign-in (``user.adapter.SocialAccountAdapter.
authenticate_by_email``) does (``mailbox_proof.opens_account``). Such a
request goes on as one for an address no account holds: the visitor sees
the same answer, and the address gets allauth's unknown-account mail.

The same rule holds when the code is used: the account may have proven
another address since, or dropped this one, and such a code then counts as
an incorrect one (``StoreConfirmLoginCodeForm``).

The codes entered for an address are counted over a day
(``user.code_attempts``); past the limit none is mailed and none is taken.

The storefront asks and confirms through allauth's headless API
(``StoreRequestLoginCodeView``, ``StoreConfirmLoginCodeView``, mounted ahead
of allauth's own in ``urls``), the identity provider's sign-in page through
allauth's own pages (``ACCOUNT_FORMS`` for the request,
``StoreConfirmLoginCodePage`` for the confirmation).
"""

from __future__ import annotations

from allauth.account.adapter import get_adapter
from allauth.account.forms import ConfirmLoginCodeForm, RequestLoginCodeForm
from allauth.account.internal.userkit import filter_users_by_email
from allauth.account.views import (
    ConfirmLoginCodeView as ConfirmLoginCodePage,
)
from allauth.headless.account.views import (
    ConfirmLoginCodeView,
    RequestLoginCodeView,
)
from allauth.headless.internal.restkit import inputs
from allauth.headless.internal.restkit.response import ErrorResponse
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from rest_framework import status

from user.code_attempts import USED_UP, USED_UP_CODE, used_up_response
from user.code_resend import NewCodeNewTimeMixin, sign_in_attempts
from user.services import mailbox_proof
lazy from user.models.account import UserAccount


class StoreRequestLoginCodeForm(RequestLoginCodeForm):
    def clean_email(self) -> str:
        """allauth keeps the first account it finds (``users[0]``, in no
        set order); the code goes to the first of the same candidates the
        address may open."""
        email = super().clean_email()
        if getattr(self, "_user", None) is not None:
            self._user = mailbox_proof.first_it_opens(
                filter_users_by_email(
                    email, is_active=True, prefer_verified=True, for_login=True
                ),
                email,
            )
        if sign_in_attempts(email).used_up():
            raise ValidationError(USED_UP, code=USED_UP_CODE)
        return email


class StoreRequestLoginCodeInput(StoreRequestLoginCodeForm, inputs.Input):
    pass


class StoreRequestLoginCodeView(RequestLoginCodeView):
    input_class = StoreRequestLoginCodeInput

    def handle_invalid_input(
        self,
        input: inputs.Input,  # noqa: A002
    ) -> ErrorResponse:
        if input.has_error("email", USED_UP_CODE):
            return used_up_response(self.request)
        return super().handle_invalid_input(input)


class StoreConfirmLoginCodeForm(ConfirmLoginCodeForm):
    """A code signs in only while its address may still open the account:
    by the time it is used, the account may have proven another address
    or dropped this one. Such a code is an incorrect one (a failed
    attempt), and nothing is proven or signed in."""

    def __init__(self, *args, user: UserAccount, email: str | None, **kwargs):
        self.user = user
        self.email = email
        super().__init__(*args, **kwargs)

    def clean_code(self) -> str:
        code = super().clean_code()
        if self.email and not mailbox_proof.opens_account(
            self.user, self.email
        ):
            raise get_adapter().validation_error("incorrect_code")
        return code


class StoreConfirmLoginCodeInput(StoreConfirmLoginCodeForm, inputs.Input):
    pass


class StoreConfirmLoginCodeView(ConfirmLoginCodeView):
    input_class = StoreConfirmLoginCodeInput

    def get_input_kwargs(self) -> dict:
        return {
            **super().get_input_kwargs(),
            "user": self.process.user,
            "email": self.process.state.get("email"),
        }

    def handle_input(self, data) -> ErrorResponse | None:
        attempts = sign_in_attempts(self.process.state["email"])
        if not attempts.take():
            return used_up_response(self.request)
        refusal = super().handle_input(data)
        if refusal is None:
            attempts.give_back()
        return refusal


class StoreConfirmLoginCodePage(NewCodeNewTimeMixin, ConfirmLoginCodePage):
    form_class = StoreConfirmLoginCodeForm

    def get_form_kwargs(self) -> dict:
        kwargs = super().get_form_kwargs()
        if self._action != "resend":
            kwargs["user"] = self._process.user
            kwargs["email"] = self._process.state.get("email")
        return kwargs

    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        attempts = sign_in_attempts(self._process.state["email"])
        refused = (
            attempts.used_up()
            if self._action == "resend"
            else not attempts.take()
        )
        if refused:
            return self._used_up()
        return super().post(request, *args, **kwargs)

    def _verify_form_valid(self, form) -> HttpResponse:
        sign_in_attempts(self._process.state["email"]).give_back()
        return super()._verify_form_valid(form)

    def _used_up(self) -> HttpResponse:
        """The page again, with an empty form: what was entered is not looked
        at."""
        get_adapter().add_message(
            self.request, messages.ERROR, message=str(USED_UP)
        )
        kwargs = self.get_form_kwargs()
        for entered in ("data", "files"):
            kwargs.pop(entered, None)
        return self.render_to_response(
            self.get_context_data(form=self.get_form_class()(**kwargs)),
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )
