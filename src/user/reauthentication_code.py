"""The code that confirms it is you, entered on the headless API and counted
over a day (``user.code_attempts``). Its page and its resend are in
``user.code_resend``."""

from __future__ import annotations

from allauth.headless.account.views import ConfirmReauthenticationCodeView

from user.code_attempts import REAUTHENTICATE
from user.counted_codes import CountedCodeMixin


class StoreConfirmReauthenticationCodeView(
    CountedCodeMixin, ConfirmReauthenticationCodeView
):
    code_purpose = REAUTHENTICATE
