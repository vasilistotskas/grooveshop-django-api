from __future__ import annotations

import logging
import time

from allauth.account.models import EmailAddress
from allauth.account.signals import (
    authentication_step_completed,
    email_changed,
    email_confirmed,
    password_changed,
    password_reset,
    user_signed_up,
)
from allauth.socialaccount.models import SocialLogin
from django.contrib.auth import get_user_model
from django.contrib.auth.signals import (
    user_logged_in,
    user_logged_out,
    user_login_failed,
)
from django.db.models.signals import post_save
from django.dispatch import receiver
from knox.models import get_token_model

from order import guest_claim
from tenant.celery import dispatch_on_commit
from user import tasks
from user.models.subscription import SubscriptionTopic, UserSubscription
from user.services import mailbox_proof
from user.services.subscription import (
    claim_guest_subscriptions,
    subscribe_account,
)
from user.signup import mark_signed_up

User = get_user_model()


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Auth-event logging.
#
# django.request only logs "Unauthorized: /_allauth/..." for auth traffic,
# which cannot distinguish a wrong password from a pending-2FA step from a
# code request — that ambiguity made the 2026-07 login incidents hard to
# debug. These receivers give each auth event one structured INFO line.
# django.contrib.auth signals fire for every login path (password, code,
# social, 2FA completion) because allauth funnels through auth_login();
# allauth's authentication_step_completed adds the per-step granularity
# (e.g. password accepted but 2FA still pending). Never log credentials.
# ---------------------------------------------------------------------------


@receiver(user_logged_in, dispatch_uid="user.log_auth_login")
def log_auth_login(sender, request, user, **kwargs):
    logger.info(
        "Auth: login completed",
        extra={
            "user_id": user.pk,
            "path": getattr(request, "path", None),
        },
    )


@receiver(
    authentication_step_completed, dispatch_uid="user.log_auth_step_completed"
)
def log_auth_step_completed(sender, request, user, method, **kwargs):
    # Fires per completed step; NOT full sign-in (2FA may still be pending).
    logger.info(
        "Auth: step completed",
        extra={
            "user_id": getattr(user, "pk", None),
            "method": str(method),
            "path": getattr(request, "path", None),
        },
    )


@receiver(user_login_failed, dispatch_uid="user.log_auth_login_failed")
def log_auth_login_failed(sender, credentials, request=None, **kwargs):
    # `credentials` may contain the password — extract identifiers only.
    identifier = None
    if isinstance(credentials, dict):
        identifier = credentials.get("email") or credentials.get("username")
    logger.warning(
        "Auth: login failed",
        extra={
            "identifier": identifier,
            "path": getattr(request, "path", None),
        },
    )


@receiver(user_logged_out, dispatch_uid="user.log_auth_logout")
def log_auth_logout(sender, request, user, **kwargs):
    logger.info(
        "Auth: logout",
        extra={
            "user_id": getattr(user, "pk", None),
            "path": getattr(request, "path", None),
        },
    )


def _revoke_knox_tokens(user) -> int:
    """Delete all Knox tokens for *user* and return the count removed."""
    result = get_token_model().objects.filter(user=user).delete()
    return result[0]


def _broadcast_force_logout(user) -> None:
    """Queue the force.logout push to the user's WebSocket group.

    The push runs on Celery after the commit (``user.tasks.
    push_force_logout``), so a channel layer that fails or stops answering
    never turns the saved change into an error (#673). The tokens are
    already revoked by the caller. ``dispatch_on_commit`` pins the schema
    active now, which the task's group name is built from.
    """
    dispatch_on_commit(tasks.push_force_logout, [user.pk, time.time()])


@receiver(
    authentication_step_completed,
    dispatch_uid="user.end_prior_access_on_code_proof",
)
def end_prior_access_on_code_proof(sender, request, user, method, **kwargs):
    """A sign-in or reauthentication code that proves an address the
    account has not verified hands the account to that mailbox
    (``user.services.mailbox_proof``).

    allauth sends this step right before it verifies the code's address,
    so the address still reads unverified here. A code through a verified
    address changes nothing. A password reset by code verifies its address
    without this step: ``ACCOUNT_PASSWORD_RESET_BY_CODE_ENABLED`` stays off
    (``tests/integration/user/test_code_proof_ends_prior_access.py``).
    """
    email = kwargs.get("email")
    if method != "code" or not email:
        return
    try:
        address = EmailAddress.objects.get_for_user(user, email)
    except EmailAddress.DoesNotExist:
        return
    if address.verified:
        return
    ended = mailbox_proof.end_prior_access(user)
    revoked = _revoke_knox_tokens(user)
    logger.info(
        "Auth: a code proved an unverified address; earlier access ended",
        extra={"user_id": user.pk, "revoked_count": revoked, **ended},
    )
    _broadcast_force_logout(user)


@receiver(
    password_changed, dispatch_uid="user.revoke_knox_tokens_on_password_change"
)
def revoke_knox_tokens_on_password_change(request, user, **kwargs):
    """
    Revoke all Knox access tokens when the user changes their password.
    ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE = True handles allauth sessions;
    this ensures Knox tokens (used for REST API + WebSocket) are also
    invalidated so any active API clients lose access immediately.
    """
    revoked = _revoke_knox_tokens(user)
    logger.info(
        "Revoked Knox tokens after password change",
        extra={"user_id": user.pk, "revoked_count": revoked},
    )
    _broadcast_force_logout(user)


@receiver(
    password_reset, dispatch_uid="user.revoke_knox_tokens_on_password_reset"
)
def revoke_knox_tokens_on_password_reset(request, user, **kwargs):
    """
    Revoke all Knox access tokens after a forgot-password reset.
    password_changed covers in-session changes; this covers the
    email-link/code reset path where the user is not logged in and
    ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE does not apply.
    """
    revoked = _revoke_knox_tokens(user)
    logger.info(
        "Revoked Knox tokens after password reset",
        extra={"user_id": user.pk, "revoked_count": revoked},
    )
    _broadcast_force_logout(user)


@receiver(email_changed, dispatch_uid="user.revoke_knox_tokens_on_email_change")
def revoke_knox_tokens_on_email_change(
    request, user, from_email_address, to_email_address, **kwargs
):
    """
    Revoke all Knox access tokens when the user changes their primary email.

    A changed email is equivalent to a changed identity — existing tokens
    may have been issued on the basis of the old email and should be
    considered stale.  ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE handles allauth
    sessions; we mirror that behaviour for Knox tokens + WebSocket here.
    """
    revoked = _revoke_knox_tokens(user)
    logger.info(
        "Revoked Knox tokens after email change",
        extra={
            "user_id": user.pk,
            "revoked_count": revoked,
            "from_email": str(from_email_address),
            "to_email": str(to_email_address),
        },
    )
    _broadcast_force_logout(user)


@receiver(user_signed_up, dispatch_uid="user.populate_profile")
def populate_profile(
    sociallogin: SocialLogin | None = None, user=None, **kwargs
):
    """Download the provider avatar for new social account signups."""
    if not sociallogin or not user:
        # Email/password signups have no sociallogin — nothing to do.
        return

    provider = sociallogin.account.provider
    picture_url = None

    match provider:
        case "facebook":
            picture_url = f"https://graph.facebook.com/{sociallogin.account.uid}/picture?type=large"
        case "google":
            picture_url = sociallogin.account.extra_data.get("picture")
        case "discord":
            avatar_id = sociallogin.account.extra_data.get("id")
            avatar_hash = sociallogin.account.extra_data.get("avatar")
            if avatar_id and avatar_hash:
                picture_url = f"https://cdn.discordapp.com/avatars/{avatar_id}/{avatar_hash}.png"
            else:
                logger.warning(
                    "Missing avatar_id or avatar_hash for Discord provider"
                )
        case "github":
            picture_url = sociallogin.account.extra_data.get("avatar_url")
        case _:
            logger.warning("Unsupported social provider: %s", provider)

    if picture_url:
        # Dispatch after the outer transaction commits so the worker can
        # always read the new user row.  (Social signups run inside an
        # atomic block; firing bare .delay() risks the task reading before
        # the INSERT is visible to the Celery worker's DB connection.)
        dispatch_on_commit(
            tasks.download_social_avatar_task,
            kwargs={"user_id": user.pk, "picture_url": picture_url},
        )


@receiver(
    post_save, sender=User, dispatch_uid="user.create_default_subscriptions"
)
def create_default_subscriptions(sender, instance, created, **kwargs):
    """Subscribe a new account to the store's default SERVICE topics.

    Only categories in ``SubscriptionTopic.AUTO_SUBSCRIBE_CATEGORIES``
    (account and system notices) — an allowlist, whatever ``is_default``
    says on anything else: consent to direct marketing must be the
    recipient's own affirmative act (GDPR art. 4(11)/7, ePrivacy art.
    13), and creating the account is not one. Those topics are joined
    from the account's preferences or the storefront newsletter form.
    """
    if created:
        default_topics = SubscriptionTopic.objects.filter(
            is_active=True,
            is_default=True,
            category__in=SubscriptionTopic.AUTO_SUBSCRIBE_CATEGORIES,
        )
        for topic in default_topics:
            subscribe_account(
                instance,
                topic,
                source=UserSubscription.Source.SIGNUP,
                language=instance.language_code or "",
            )


# ---------------------------------------------------------------------------
# Guest newsletter subscriptions and guest orders follow the address to its
# account — but only once the account has PROVEN it owns the address. A guest
# row carries its subscriber's consent record, an order its buyer's name,
# address and phone; attaching either on an unverified address would hand
# one person's data (and IP/user agent) to whoever typed their email into a
# signup form. Each claim has its own receiver for each event, one
# responsibility each.
# ---------------------------------------------------------------------------


@receiver(email_confirmed, dispatch_uid="user.claim_guest_subs_on_confirm")
def claim_guest_subscriptions_on_email_confirmed(
    sender, request, email_address, **kwargs
):
    if email_address.verified:
        claim_guest_subscriptions(email_address.user, email_address.email)


@receiver(email_confirmed, dispatch_uid="user.claim_guest_orders_on_confirm")
def claim_guest_orders_on_email_confirmed(
    sender, request, email_address, **kwargs
):
    if email_address.verified:
        guest_claim.claim_guest_orders(email_address.user, email_address.email)


@receiver(user_signed_up, dispatch_uid="user.mark_session_signed_up")
def mark_session_signed_up(sender, request, user, **kwargs):
    """The session's first signed-in answer says it created the account
    (``user.signup``). allauth sends the signal without a request when
    an account is made outside a request (a management command)."""
    if request is not None:
        mark_signed_up(request, user)


@receiver(user_signed_up, dispatch_uid="user.claim_guest_subs_on_signup")
def claim_guest_subscriptions_on_signup(sender, request, user, **kwargs):
    # A social signup arrives with the provider's address already
    # verified (allauth saves the EmailAddress rows before this signal),
    # so no ``email_confirmed`` follows. An email/password signup has
    # none verified yet and is claimed on confirmation instead.
    for address in EmailAddress.objects.filter(user=user, verified=True):
        claim_guest_subscriptions(user, address.email)


@receiver(user_signed_up, dispatch_uid="user.claim_guest_orders_on_signup")
def claim_guest_orders_on_signup(sender, request, user, **kwargs):
    # A social signup's verified address, as for the subscriptions above.
    for address in EmailAddress.objects.filter(user=user, verified=True):
        guest_claim.claim_guest_orders(user, address.email)
