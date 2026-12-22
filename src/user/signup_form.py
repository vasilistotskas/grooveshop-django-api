"""What the store asks at every sign-up, beside allauth's own fields.

``ACCOUNT_SIGNUP_FORM_CLASS``: allauth builds each of its sign-up forms (an
email and a password, a passkey, a provider whose sign-up is finished by
form; headless or on its own pages) on this one, and calls ``signup`` as it
saves the account, in the request's transaction (``urls._atomic``). A
provider's sign-up that needs no form asks nothing. allauth never saves a
sign-up for an address that has an account
(``BaseSignupForm.try_save``), so what is asked here is then dropped and the
answer is the same.
"""

from __future__ import annotations

from django import forms
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _

from emails.models import EmailOptOut
from user.services.subscription import refuse_marketing_without_consent
lazy from user.models.account import UserAccount


class StoreSignupForm(forms.Form):
    #: Law 3471/2006 art. 11(3): a store may write to a customer about
    #: similar products without asking first only when they could refuse as
    #: their address was collected. It is no consent.
    marketing_opt_out = forms.BooleanField(
        required=False,
        label=_("I do not want emails about similar products and offers"),
    )

    def signup(self, request: HttpRequest, user: UserAccount) -> None:
        if self.cleaned_data["marketing_opt_out"]:
            refuse_marketing_without_consent(
                user.email, source=EmailOptOut.Source.SIGNUP
            )
