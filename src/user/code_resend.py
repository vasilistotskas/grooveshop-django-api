"""A sign-in, verification or reauthentication code sent again lives its
full time.

allauth counts a code's time (``ACCOUNT_LOGIN_BY_CODE_TIMEOUT``,
``ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT``) from the ``at`` its process
got when the first code was made. ``resend`` and ``change_to`` make a new code
and leave ``at`` alone, so a code asked for again at 4:50 died ten seconds
later. The sign-in that waits for the code has a time of its own
(``ACCOUNT_LOGIN_TIMEOUT``, from ``Login.initiated_at``), which the resends
would outlast. A session can hold a sign-in that waits for something else (a
second factor) beside a code: that one's time runs on.

allauth has no hook between making a code and keeping it, and its views name
the processes themselves, so every view that sends a code again is mounted from
here (``urls``), ahead of allauth's own, with :class:`NewCodeNewTimeMixin`
(``user.login_code`` holds the sign-in code's page). What bounds a process is
still allauth's: the resends and changes it allows and the wrong attempts,
which a new code does not reset.

The code of a sign-up is not in the session; ``user.kept_signup`` gives it a new
one's time itself.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

from allauth.account.internal.constants import LoginStageKey
from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
)
from allauth.account.internal.flows.reauthenticate_by_code import (
    REAUTHENTICATION_CODE_SESSION_KEY,
)
from allauth.account.internal.stagekit import LOGIN_SESSION_KEY
from allauth.account.stages import LoginStageController
from allauth.account.views import (
    ConfirmReauthenticationCodeView as ConfirmReauthenticationCodePage,
)
from allauth.headless.account.views import (
    ResendLoginCodeView,
    ResendReauthenticationCodeView,
)
from django.contrib.sessions.backends.base import SessionBase
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django.views import View

from user.code_attempts import REAUTHENTICATE, SIGN_IN, CodeAttempts
from user.counted_codes import CountedCodePageMixin
from user.signup_views import (
    SignupAddressView,
    SignupCodePage,
    SignupResendView,
)

#: The stage a sign-in waits in for each of the codes. A reauthentication has
#: none: its customer is signed in.
_STAGE_OF_CODE = {
    EMAIL_VERIFICATION_CODE_SESSION_KEY: LoginStageKey.VERIFY_EMAIL.value,
    LOGIN_SESSION_KEY: LoginStageKey.LOGIN_BY_CODE.value,
}


def _pending_codes(session: SessionBase) -> Iterator[tuple[str, dict]]:
    """The state of each code the session waits for, by a name of its own."""
    for key in (
        EMAIL_VERIFICATION_CODE_SESSION_KEY,
        REAUTHENTICATION_CODE_SESSION_KEY,
    ):
        if state := session.get(key):
            yield key, state
    login = session.get(LOGIN_SESSION_KEY) or {}
    stages = login.get("state", {}).get("stages", {})
    if state := stages.get(LoginStageKey.LOGIN_BY_CODE.value, {}).get("data"):
        yield LOGIN_SESSION_KEY, state


def _codes_sent_again(session: SessionBase) -> dict[str, int]:
    """How many times each pending code was replaced. allauth counts a
    resend and a change of address only once the new code went out, for an
    address with an account and for one without alike."""
    return {
        name: state["resend_count"] + state["change_count"]
        for name, state in _pending_codes(session)
    }


def _sign_in_waiting_for(session: SessionBase, name: str) -> dict | None:
    """The pending sign-in, when it waits for the code of that *name*."""
    login = session.get(LOGIN_SESSION_KEY)
    if login and login["state"]["stages"]["current"] == _STAGE_OF_CODE.get(
        name
    ):
        return login
    return None


class NewCodeNewTimeMixin(View):
    """Start the time of each code this request replaced again, and that of
    the sign-in waiting for it."""

    def dispatch(
        self, request: HttpRequest, *args, **kwargs
    ) -> HttpResponseBase:
        before = _codes_sent_again(request.session)
        response = super().dispatch(request, *args, **kwargs)
        after = _codes_sent_again(request.session)
        now = time.time()
        for name, state in _pending_codes(request.session):
            if name in before and after[name] > before[name]:
                state["at"] = now
                if login := _sign_in_waiting_for(request.session, name):
                    login["initiated_at"] = now
                request.session.modified = True
        return response


class StoreResendLoginCodeView(NewCodeNewTimeMixin, ResendLoginCodeView):
    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        stage = LoginStageController.enter(request, LoginStageKey.LOGIN_BY_CODE)
        if stage:
            CodeAttempts(SIGN_IN, stage.state["email"]).refuse_if_used_up(
                request
            )
        return super().post(request, *args, **kwargs)


class StoreResendEmailVerificationCodeView(
    NewCodeNewTimeMixin, SignupResendView
):
    pass


class StoreResendReauthenticationCodeView(
    NewCodeNewTimeMixin, ResendReauthenticationCodeView
):
    pass


class StoreManageEmailView(NewCodeNewTimeMixin, SignupAddressView):
    """A corrected address (POST) and a code asked for again (PUT)."""


class StoreConfirmEmailVerificationCodePage(
    NewCodeNewTimeMixin, SignupCodePage
):
    pass


class StoreConfirmReauthenticationCodePage(
    NewCodeNewTimeMixin, CountedCodePageMixin, ConfirmReauthenticationCodePage
):
    code_purpose = REAUTHENTICATE
