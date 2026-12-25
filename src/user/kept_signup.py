"""A sign-up kept with its pending code until its address is corrected.

allauth makes no account for a sign-up whose address already has one: it mails
the owner of the address and waits for a code. A shopper who typed somebody
else's address then corrects it (``user.signup_address``), and the account is
made at that moment, as they asked for it. What the sign-up needs for that is
kept here, in the state of the code it waits for, so it ends with the code: the
password as its hash, never the password itself; the refusal of marketing mail;
a passkey or a provider's sign-in in place of the password; the page the shopper
came from; and the headers a sign-up is read for.

The sign-up forms below keep it, on the headless API and on allauth's pages. A
provider's sign-up that needs no form is kept by the adapter
(``user.adapter``), which allauth calls around it.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.forms import BaseSignupForm, SignupForm
from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
)
from allauth.account.internal.stagekit import stash_login, unstash_login
from allauth.account.signals import user_signed_up
from allauth.account.utils import get_next_redirect_url
from allauth.headless.account.inputs import SignupInput
from allauth.headless.account.views import SignupView
from allauth.headless.mfa.inputs import SignupWebAuthnInput
from allauth.headless.socialaccount.inputs import (
    SignupInput as ProviderSignupInput,
)
from allauth.headless.socialaccount.views import ProviderSignupView
from allauth.socialaccount import app_settings as provider_settings
from allauth.socialaccount.adapter import get_adapter as get_provider_adapter
from allauth.socialaccount.forms import SignupForm as ProviderSignupForm
from allauth.socialaccount.internal.flows.login import record_authentication
from allauth.socialaccount.models import SocialAccount, SocialLogin
from django.core.exceptions import ValidationError
from django.http import HttpRequest

from core.utils.i18n import resolve_request_language
from loyalty.referrals import CODE_HEADER
from user.models.account import UserAccount
from user.signup_form import MARKETING_OPT_OUT_HEADER, record_marketing_refusal

#: In the state of the pending verification code.
KEPT_SIGNUP = "kept_signup"

#: What a sign-up is read for beside its body.
_HEADERS = (CODE_HEADER, MARKETING_OPT_OUT_HEADER)


def keep(
    request: HttpRequest,
    *,
    form: Any = None,
    sociallogin: SocialLogin | None = None,
) -> None:
    """Keep the sign-up *request* asked for with the code it now waits for.
    Nothing waits when the code was refused: nothing is kept then."""
    state = request.session.get(EMAIL_VERIFICATION_CODE_SESSION_KEY)
    if state is None:
        return
    kept: dict[str, Any] = {
        "email": state["email"],
        "headers": {
            name: request.headers[name]
            for name in _HEADERS
            if name in request.headers
        },
        "marketing_opt_out": form is not None
        and form.cleaned_data["marketing_opt_out"],
        "by_passkey": getattr(form, "by_passkey", False),
    }
    if sociallogin is not None:
        kept["sociallogin"] = sociallogin.serialize()
        kept["redirect_url"] = sociallogin.get_redirect_url(request)
    else:
        adapter = get_account_adapter(request)
        account = adapter.save_user(
            request, adapter.new_user(request), form, commit=False
        )
        kept["password"] = account.password
        kept["redirect_url"] = get_next_redirect_url(request)
    state[KEPT_SIGNUP] = kept
    request.session.modified = True


def can_be_made(kept: dict[str, Any]) -> bool:
    """A provider's account that has signed up since makes no second one."""
    if "sociallogin" not in kept:
        return True
    account = SocialLogin.deserialize(kept["sociallogin"]).account
    return not SocialAccount.objects.filter(
        provider=account.provider, uid=account.uid
    ).exists()


@dataclass(slots=True)
class MadeAccount:
    """The account of a kept sign-up, saved. :meth:`announce` follows once its
    code is on the way."""

    user: UserAccount
    kept: dict[str, Any]
    request: HttpRequest
    sociallogin: SocialLogin | None

    def announce(self) -> None:
        """What allauth does with an account just made
        (``flows.signup.complete_signup``), for a sign-up that waits for its
        code already: tell the receivers, and give the waiting sign-in its
        customer."""
        signal_kwargs = {}
        if self.sociallogin is not None:
            signal_kwargs = {"sociallogin": self.sociallogin}
            record_authentication(self.request, self.sociallogin)
        user_signed_up.send(
            sender=UserAccount,
            request=self.request,
            user=self.user,
            **signal_kwargs,
        )
        login = unstash_login(self.request, peek=True)
        if login is None:
            return
        login.user = self.user
        login.email = None
        login.redirect_url = self.kept["redirect_url"]
        login.signal_kwargs = signal_kwargs
        if self.sociallogin is not None:
            login.email_verification = provider_settings.EMAIL_VERIFICATION
        if self.kept["by_passkey"]:
            login.state["passkey_signup"] = True
        stash_login(self.request, login)


def make_account(
    request: HttpRequest, kept: dict[str, Any], email: str
) -> MadeAccount:
    """Save the account of a kept sign-up under *email*. Its address row is
    the caller's to add."""
    request = _with_headers(request, kept["headers"])
    adapter = get_account_adapter(request)
    sociallogin = None
    if "sociallogin" in kept:
        sociallogin = SocialLogin.deserialize(kept["sociallogin"])
        user = sociallogin.user
    else:
        user = adapter.new_user(request)
        user.password = kept["password"]
    assert isinstance(user, UserAccount)
    # The username comes from the address the sign-up began with, as it does
    # for an account that exists when its address is corrected.
    if user.username:
        try:
            adapter.clean_username(user.username)
        except ValidationError:
            user.username = ""
    user.email = kept["email"]
    adapter.populate_username(request, user)
    user.email = email
    if sociallogin is not None:
        sociallogin.email_addresses = []
        get_provider_adapter(request).save_user(request, sociallogin)
    else:
        user.language_code = resolve_request_language(request)
        user.save()
    record_marketing_refusal(request, user, ticked=kept["marketing_opt_out"])
    return MadeAccount(user, kept, request, sociallogin)


def _with_headers(request: HttpRequest, headers: dict[str, str]) -> HttpRequest:
    """*request*, its session shared, carrying the sign-up's *headers* and
    none of its own by those names."""
    carrying = copy.copy(request)
    carrying.META = dict(request.META)
    carrying.__dict__.pop("headers", None)
    for name in _HEADERS:
        key = "HTTP_" + name.upper().replace("-", "_")
        carrying.META.pop(key, None)
        if name in headers:
            carrying.META[key] = headers[name]
    return carrying


class KeepsSignupMixin(BaseSignupForm):
    """A sign-up form that keeps a sign-up it makes no account for."""

    def try_save(self, request: HttpRequest):
        user, response = super().try_save(request)
        if self.account_already_exists:
            keep(
                request,
                form=self,
                sociallogin=getattr(self, "sociallogin", None),
            )
        return user, response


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
