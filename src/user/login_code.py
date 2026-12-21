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

The storefront asks through allauth's headless API (``StoreRequestLoginCodeView``,
mounted ahead of allauth's own in ``urls``), the identity provider's
sign-in page through allauth's own pages (``ACCOUNT_FORMS``).
"""

from __future__ import annotations

from allauth.account.forms import RequestLoginCodeForm
from allauth.account.internal.userkit import filter_users_by_email
from allauth.headless.account.views import RequestLoginCodeView
from allauth.headless.internal.restkit import inputs

from user.services import mailbox_proof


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
        return email


class StoreRequestLoginCodeInput(StoreRequestLoginCodeForm, inputs.Input):
    pass


class StoreRequestLoginCodeView(RequestLoginCodeView):
    input_class = StoreRequestLoginCodeInput
