"""A sign-up, kept until the code mailed to its address is entered.

The account is made at that moment and not before
(:meth:`KeptSignup.make_account`), so every account of a sign-up has a proven
address. Until then the sign-up is an entry in Redis under a random name: what
the shopper asked for, the address, the code and allauth's counters of resends,
corrections and wrong attempts. The session holds the name, and allauth's
pending sign-in with no customer in it. The entry lives as long as its code
(``ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT`` from the last mail) and then
nothing of the sign-up is left. The password is kept as its hash.

What the sign-up was read for is kept with it: the refusal of marketing mail, a
passkey or a provider's sign-in in place of the password, the page the shopper
came from, their language, the referral code, and, with their consent, what the
Meta registration event needs.

An address that has an account gets a mail that says so and no code. Which mail
goes out is decided at each mail.

The forms and views that begin a kept sign-up and act on it are in
``user.signup_views``. A sign-up that needs no code (a provider that vouches for
the address) is allauth's.
"""

from __future__ import annotations

import copy
import math
import secrets
import time
from typing import Any, Self

from allauth.account import app_settings
from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.internal.flows.email_verification import (
    add_email_verification_sent_message,
    handle_verification_email_rate_limit,
)
from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
    EmailVerificationProcess,
)
from allauth.account.internal.flows.manage_email import assess_unique_email
from allauth.account.internal.stagekit import (
    LOGIN_SESSION_KEY,
    clear_login,
    stash_login,
    unstash_login,
)
from allauth.account.internal.userkit import user_id_to_str
from allauth.account.models import EmailAddress, Login
from allauth.account.signals import user_signed_up
from allauth.account.stages import EmailVerificationStage, LoginStageController
from allauth.account.utils import (
    get_next_redirect_url,
    setup_user_email,
)
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount import app_settings as provider_settings
from allauth.socialaccount.adapter import get_adapter as get_provider_adapter
from allauth.socialaccount.internal.flows.login import record_authentication
from allauth.socialaccount.models import SocialAccount, SocialLogin
from django import db
from django.core import cache as django_cache
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.utils.functional import cached_property

from core.cache_backend import STRICT_NAMESPACE
from core.db.locks import held_across_calls
from core.utils.i18n import resolve_request_language
from loyalty.referrals import CODE_HEADER
from meta_capi import request_context as ads
from user.code_attempts import PROVE_ADDRESS, CodeAttempts, SignUpMails
from user.models.account import UserAccount
from user.signup_form import MARKETING_OPT_OUT_HEADER, record_marketing_refusal

#: In the session: the name of the kept sign-up.
KEPT_SIGNUP = "grooveshop_kept_signup"
#: In Redis, before the name. Strict: a sign-up that could not be kept is
#: refused (503), never answered as if it were.
KEPT_PREFIX = f"{STRICT_NAMESPACE}kept-signup:"

#: In the state beside allauth's own fields: what the shopper asked for.
_ASKED = "asked"


def _meta_key(header: str) -> str:
    return "HTTP_" + header.upper().replace("-", "_")


_LANGUAGE = _meta_key("X-Language")
#: What a sign-up is read for beside its body, as ``request.META`` names it.
_READ = (_meta_key(CODE_HEADER), _meta_key(MARKETING_OPT_OUT_HEADER))
#: The same, for a visitor who allowed advertising.
_READ_WITH_AD_CONSENT = (
    ads.CONSENT_ADS_HEADER,
    ads.META_FBP_HEADER,
    ads.META_FBC_HEADER,
    ads.META_EVENT_ID_HEADER,
)


#: A header with a longer value is not kept: a referral code and a click id are
#: far shorter. As long as Django lets the page to go back to be
#: (``django.utils.http.MAX_URL_LENGTH``).
LONGEST_KEPT = 2048


class SignupEnded(ImmediateHttpResponse):
    """Ends a provider's sign-up that has been kept, or that turned out to be a
    sign-in, with its answer."""


def needs_code() -> bool:
    return (
        app_settings.EMAIL_VERIFICATION
        == app_settings.EmailVerificationMethod.MANDATORY
        and app_settings.EMAIL_VERIFICATION_BY_CODE_ENABLED
    )


def has_account(email: str) -> bool:
    return assess_unique_email(email) is not True


def address_to_prove(sociallogin: SocialLogin) -> str | None:
    """The address a provider's sign-up must be kept for. None when there is
    none yet (allauth asks for it by form), and when the provider vouches for
    one no account has."""
    if not needs_code() or not sociallogin.email_addresses:
        return None
    email = sociallogin.email_addresses[0].email.lower()
    vouched = any(address.verified for address in sociallogin.email_addresses)
    return None if vouched and not has_account(email) else email


def begin(
    request: HttpRequest,
    *,
    email: str,
    form: Any = None,
    sociallogin: SocialLogin | None = None,
) -> HttpResponse:
    """Keep the sign-up *request* asks for, in place of one this session had
    kept, and mail its address. Raises allauth's 429 when that address had a
    mail a moment ago; nothing is kept then."""
    state = KeptSignup.initial_state(None, email)
    state[_ASKED] = _asked(request, form, sociallogin)
    signup = KeptSignup(request, secrets.token_urlsafe(32), state)
    signup.generate_code()
    signup.send()
    if (earlier := request.session.get(KEPT_SIGNUP)) is not None:
        django_cache.cache.delete(KEPT_PREFIX + earlier)
    request.session.pop(EMAIL_VERIFICATION_CODE_SESSION_KEY, None)
    request.session[KEPT_SIGNUP] = signup.name
    signup.persist()
    # The sign-in that goes on once the code is entered, at the stage allauth
    # brings a sign-up to.
    login = Login(user=None, signup=True)
    stages = LoginStageController(request, login)
    for stage in stages.get_stages():
        if stage.key == EmailVerificationStage.key:
            stages.set_current(stage.key)
            break
        stages.set_handled(stage.key)
    stash_login(request, login)
    response = get_account_adapter(request).respond_email_verification_sent(
        request, None
    )
    assert isinstance(response, HttpResponse)
    return response


def _asked(
    request: HttpRequest, form: Any, sociallogin: SocialLogin | None
) -> dict[str, Any]:
    read = _READ
    if ads.visitor_context(request) is not None:
        read += _READ_WITH_AD_CONSENT
    asked: dict[str, Any] = {
        "meta": {
            **{
                key: request.META[key]
                for key in read
                if len(request.META.get(key, "")) <= LONGEST_KEPT
                and key in request.META
            },
            _LANGUAGE: resolve_request_language(request),
        },
        "marketing_opt_out": form is not None
        and form.cleaned_data["marketing_opt_out"],
        "by_passkey": getattr(form, "by_passkey", False),
    }
    if sociallogin is not None:
        asked["sociallogin"] = sociallogin.serialize()
        asked["redirect_url"] = sociallogin.get_redirect_url(request)
    else:
        adapter = get_account_adapter(request)
        account = adapter.save_user(
            request, adapter.new_user(request), form, commit=False
        )
        asked["password"] = account.password
        asked["redirect_url"] = get_next_redirect_url(request)
    return asked


class KeptSignup(EmailVerificationProcess):
    """allauth's pending code of a sign-up, kept in Redis, with no account."""

    def __init__(self, request: HttpRequest, name: str, state: dict) -> None:
        self.name = name
        super().__init__(request=request, state=state)

    @classmethod
    def resume(cls, request: HttpRequest) -> Self | None:
        """The sign-up this session has kept, if its code still lives. The
        request's transaction holds it, and its address, against another
        request: only one of two at the same moment corrects it, spends an
        attempt or makes the account."""
        name = request.session.get(KEPT_SIGNUP)
        if name is None or request.user.is_authenticated:
            return None
        hold(name)
        state = django_cache.cache.get(KEPT_PREFIX + name)
        if state is None:
            # Over: its time ran out, or a request at the same moment made the
            # account. That one's sign-in replaced this session, and there is
            # nothing left here to write to.
            key = request.session.session_key
            if key is not None and request.session.exists(key):
                _forget(request)
            return None
        signup = cls(request, name, state)
        hold(signup.email)
        return signup.abort_if_invalid()

    def persist(self) -> None:
        left = self.state["at"] + self.timeout - time.time()
        django_cache.cache.set(
            KEPT_PREFIX + self.name, self.state, max(1, math.ceil(left))
        )

    def abort(self) -> None:
        django_cache.cache.delete(KEPT_PREFIX + self.name)
        _forget(self.request)

    @cached_property
    def email_address(self) -> EmailAddress:
        """Not saved, and of nobody: the mail names no account."""
        return EmailAddress(
            user=UserAccount(
                email=self.email,
                language_code=self.state[_ASKED]["meta"][_LANGUAGE],
            ),
            email=self.email,
        )

    def send(self, skip_enumeration_mails: bool = False) -> None:
        """The daily limits (``user.code_attempts``) come before the mail is
        chosen, and count one that is not sent too."""
        handle_verification_email_rate_limit(self.request, self.email)
        CodeAttempts(PROVE_ADDRESS, self.email).refuse_if_used_up(self.request)
        mails = SignUpMails(self.email)
        if not mails.take():
            mails.refuse(self.request)
        adapter = get_account_adapter(self.request)
        if not has_account(self.email):
            adapter.send_confirmation_mail(self.request, self, signup=True)
        elif not skip_enumeration_mails:
            adapter.send_account_already_exists_mail(self.email)
        add_email_verification_sent_message(
            self.request, self.email, signup=True
        )

    @property
    def can_change(self) -> bool:
        return not self.is_change_quota_reached(
            app_settings.EMAIL_VERIFICATION_MAX_CHANGE_COUNT
        )

    def change_to(
        self, email: str, account_already_exists: bool = False
    ) -> None:
        with self.state_transaction():
            self.generate_code()
            self.record_change(email=email.lower())
            self.send()
        self._live_again()

    def resend(self) -> None:
        with self.state_transaction():
            self.generate_code()
            self.send(skip_enumeration_mails=True)
        self.record_resend()
        self._live_again()

    def _live_again(self) -> None:
        """A new code has its full time, and so does the sign-in that waits
        for it (``user.code_resend``)."""
        self.state["at"] = time.time()
        self.persist()
        login = self.request.session.get(LOGIN_SESSION_KEY)
        if login and login["user_pk"] is None:
            login["initiated_at"] = self.state["at"]
            self.request.session.modified = True

    def make_account(self) -> bool:
        """Make the account, its code entered, and hand over to allauth: the
        session then waits for the code of an account that exists, as if
        ``flows.signup.complete_signup`` had begun it. False when the
        provider's account has signed up elsewhere since; the sign-up is over
        then."""
        asked = self.state[_ASKED]
        sociallogin = None
        if "sociallogin" in asked:
            sociallogin = SocialLogin.deserialize(asked["sociallogin"])
            account = sociallogin.account
            hold(f"{account.provider}:{account.uid}")
            if SocialAccount.objects.filter(
                provider=account.provider, uid=account.uid
            ).exists():
                self.abort()
                return False
        request = _as_it_was_asked(self.request, asked["meta"])
        user = self._save_account(request, asked, sociallogin)
        self._sign_in_goes_on(request, asked, sociallogin, user)
        return True

    def _save_account(
        self,
        request: HttpRequest,
        asked: dict[str, Any],
        sociallogin: SocialLogin | None,
    ) -> UserAccount:
        adapter = get_account_adapter(request)
        if sociallogin is not None:
            user = sociallogin.user
        else:
            user = adapter.new_user(request)
        assert isinstance(user, UserAccount)
        user.email = self.email
        user.language_code = asked["meta"][_LANGUAGE]
        if user.username:
            try:
                adapter.clean_username(user.username)
            except ValidationError:
                user.username = ""
        adapter.populate_username(request, user)
        if sociallogin is not None:
            # The code proves the one address the account begins with.
            sociallogin.email_addresses = []
            get_provider_adapter(request).save_user(request, sociallogin)
        else:
            user.password = asked["password"]
            user.save()
            setup_user_email(request, user, [])
        record_marketing_refusal(
            request, user, ticked=asked["marketing_opt_out"]
        )
        return user

    def _sign_in_goes_on(
        self,
        request: HttpRequest,
        asked: dict[str, Any],
        sociallogin: SocialLogin | None,
        user: UserAccount,
    ) -> None:
        signal_kwargs = {}
        if sociallogin is not None:
            signal_kwargs = {"sociallogin": sociallogin}
            record_authentication(request, sociallogin)
        user_signed_up.send(
            sender=UserAccount, request=request, user=user, **signal_kwargs
        )
        login = unstash_login(request, peek=True)
        # The views let a code in only at the stage of a pending sign-in.
        assert login is not None
        login.user = user
        login.redirect_url = asked["redirect_url"]
        login.signal_kwargs = signal_kwargs
        if sociallogin is not None:
            login.email_verification = provider_settings.EMAIL_VERIFICATION
        if asked["by_passkey"]:
            login.state["passkey_signup"] = True
        stash_login(request, login)
        request.session[EMAIL_VERIFICATION_CODE_SESSION_KEY] = {
            **{k: v for k, v in self.state.items() if k != _ASKED},
            "user_id": user_id_to_str(user),
        }
        del request.session[KEPT_SIGNUP]
        django_cache.cache.delete(KEPT_PREFIX + self.name)


def hold(what: str) -> None:
    """Hold a kept sign-up, an address or a provider's account against another
    request until this one's transaction ends."""
    assert db.connection.in_atomic_block
    with held_across_calls(f"{db.connection.schema_name}:kept-signup:{what}"):
        pass


def _forget(request: HttpRequest) -> None:
    """Drop the name, and the sign-in that waited, unless another customer's
    has taken its place."""
    request.session.pop(KEPT_SIGNUP, None)
    login = request.session.get(LOGIN_SESSION_KEY)
    if login and login["user_pk"] is None:
        clear_login(request)


def _as_it_was_asked(request: HttpRequest, meta: dict[str, str]) -> HttpRequest:
    """*request*, its session shared, carrying what the sign-up's own request
    was read for and nothing of its own by those names."""
    carrying = copy.copy(request)
    carrying.META = {
        key: value
        for key, value in request.META.items()
        if key not in (*_READ, *_READ_WITH_AD_CONSENT, _LANGUAGE)
    } | meta
    carrying.__dict__.pop("headers", None)
    return carrying
