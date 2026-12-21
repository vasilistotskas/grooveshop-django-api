from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialLogin

from tests.utils.signed_out import signed_out_request
from user.adapter import SocialAccountAdapter
from user.models.account import UserAccount


def provider_signup(email: str, *, verified: bool = True) -> UserAccount:
    """Sign up through a provider that gives *email*, saved as allauth's
    callback saves a new account (``SocialAccountAdapter.save_user``)."""
    sociallogin = SocialLogin(
        user=UserAccount(email=email),
        account=SocialAccount(provider="google", uid=email),
        email_addresses=[
            EmailAddress(email=email, verified=verified, primary=True)
        ],
    )
    return SocialAccountAdapter().save_user(signed_out_request(), sociallogin)
