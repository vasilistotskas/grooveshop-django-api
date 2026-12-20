"""A code that proves an address the account never verified hands the
account to that mailbox.

Sign-in and reauthentication by code verify the address the code went to
(allauth's ``verify_email_indirectly``). When that address was not
verified yet, the person who proved it need not be the person who set the
account up: the account may have been created, or had its address changed,
by someone else. So every way into the account that existed before the
proof ends, and the mailbox owner keeps only the session the code opens
(and sets a password again by code). allauth does the same to the password
when a provider's verified address signs into an account
(``SOCIALACCOUNT_EMAIL_AUTHENTICATION``).

Called from ``user.signals.end_prior_access_on_code_proof``, which also
revokes the account's Knox tokens.
"""

from __future__ import annotations

import logging

from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.adapter import get_adapter as get_sessions_adapter
from allauth.usersessions.models import UserSession

from user.models.account import UserAccount

logger = logging.getLogger(__name__)


def end_prior_access(user: UserAccount) -> dict[str, int]:
    """End every way into *user* but the request's own session: the
    password, linked provider accounts, authenticators (TOTP, passkeys,
    recovery codes) and every signed-in session but the current request's.

    Returns what was ended, by kind, for the caller's log line."""
    had_password = user.has_usable_password()
    if had_password:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    social = SocialAccount.objects.filter(user=user).delete()[0]
    authenticators = Authenticator.objects.filter(user=user).delete()[0]
    sessions = [
        session
        for session in UserSession.objects.filter(user_id=user.pk)
        if not session.is_current()
    ]
    get_sessions_adapter().end_sessions(sessions)
    return {
        "password": int(had_password),
        "social_accounts": social,
        "authenticators": authenticators,
        "sessions": len(sessions),
    }
