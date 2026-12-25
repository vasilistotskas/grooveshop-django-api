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

from user.code_attempts import SIGN_IN, CodeAttempts
from user.code_resend import NewCodeNewTimeMixin
from user.counted_codes import CountedCodeMixin, CountedCodePageMixin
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
        attempts = CodeAttempts(SIGN_IN, email)
        if attempts.used_up():
            raise attempts.error()
        return email


class StoreRequestLoginCodeInput(StoreRequestLoginCodeForm, inputs.Input):
    pass


class StoreRequestLoginCodeView(RequestLoginCodeView):
    input_class = StoreRequestLoginCodeInput

    def handle_invalid_input(
        self,
        input: inputs.Input,  # noqa: A002
    ) -> ErrorResponse:
        if input.has_error("email", CodeAttempts.code):
            CodeAttempts(SIGN_IN, input.data["email"]).refuse(self.request)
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


class StoreConfirmLoginCodeView(CountedCodeMixin, ConfirmLoginCodeView):
    input_class = StoreConfirmLoginCodeInput
    code_purpose = SIGN_IN

    def get_input_kwargs(self) -> dict:
        return {
            **super().get_input_kwargs(),
            "user": self.process.user,
            "email": self.process.state.get("email"),
        }


class StoreConfirmLoginCodePage(
    NewCodeNewTimeMixin, CountedCodePageMixin, ConfirmLoginCodePage
):
    form_class = StoreConfirmLoginCodeForm
    code_purpose = SIGN_IN

    def get_form_kwargs(self) -> dict:
        kwargs = super().get_form_kwargs()
        if self._action != "resend":
            kwargs["user"] = self._process.user
            kwargs["email"] = self._process.state.get("email")
        return kwargs
