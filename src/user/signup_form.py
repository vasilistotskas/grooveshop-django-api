"""What the store asks at every sign-up, beside allauth's own fields.

``ACCOUNT_SIGNUP_FORM_CLASS``: allauth builds each of its sign-up forms (an
email and a password, a passkey, a provider whose sign-up is finished by
form; headless or on its own pages) on this one, and calls ``signup`` as it
saves the account, in the request's transaction (``urls._atomic``). A
provider's sign-up that needs no form answers in a header instead
(``MARKETING_OPT_OUT_HEADER``), which ``user.adapter`` reads as it saves the
account. The form is read at the sign-up; ``signup``'s work is done when the
account is made (``user.kept_signup``), which for a sign-up that needs a code is
when the code is entered. An address that has an account makes none, and what
was asked here goes with the kept sign-up.
"""

from __future__ import annotations

from django import forms
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _

from emails.models import EmailOptOut
from user.services.subscription import refuse_marketing_without_consent
lazy from user.models.account import UserAccount

#: The header the storefront sends with a request that can create an account
#: when the shopper refused marketing email before they chose a provider.
#: Only :data:`REFUSED` is a refusal.
MARKETING_OPT_OUT_HEADER = "X-Marketing-Opt-Out"
REFUSED = "1"


def record_marketing_refusal(
    request: HttpRequest, user: UserAccount, *, ticked: bool = False
) -> None:
    """Keep that *user*, whose account *request* creates, refused the
    marketing email sent without consent: on the sign-up form (*ticked*) or
    in the header. Runs in the transaction that saves the account."""
    if ticked or request.headers.get(MARKETING_OPT_OUT_HEADER) == REFUSED:
        refuse_marketing_without_consent(user, source=EmailOptOut.Source.SIGNUP)


class StoreSignupForm(forms.Form):
    #: Law 3471/2006 art. 11(3): a store may write to a customer about
    #: similar products without asking first only when they could refuse as
    #: their address was collected. It is no consent.
    marketing_opt_out = forms.BooleanField(
        required=False,
        label=_("I do not want emails about similar products and offers"),
    )

    def signup(self, request: HttpRequest, user: UserAccount) -> None:
        record_marketing_refusal(
            request, user, ticked=self.cleaned_data["marketing_opt_out"]
        )
