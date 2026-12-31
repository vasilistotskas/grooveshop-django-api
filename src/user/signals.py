from __future__ import annotations

import logging
import time

from allauth.account.signals import (
    authentication_step_completed,
    email_added,
    email_changed,
    email_confirmed,
    password_changed,
    password_reset,
    password_set,
    user_signed_up,
)
from allauth.socialaccount.models import SocialLogin
from allauth.usersessions.models import UserSession
from django import db
from django.conf import settings
from django.contrib.auth import SESSION_KEY, get_user_model
from django.contrib.auth.signals import (
    user_logged_in,
    user_logged_out,
    user_login_failed,
)
from django.db import transaction
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django_tenants.utils import get_public_schema_name

from core.api.tokens import date_token
from core.session_store import session_key_changed, session_row_changing
from tenant.celery import dispatch_on_commit
from user import tasks
from user.models.login_token import LoginToken
from user.models.photo_removal import PhotoRemoval
from user.models.subscription import SubscriptionTopic, UserSubscription
from user.services import logins, mailbox_proof, photo_removal
from user.services.subscription import subscribe_account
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


@receiver(user_logged_in, dispatch_uid="user.date_the_login")
@transaction.atomic
def date_the_login(sender, request, user, **kwargs):
    """A sign-in over a session that is signed in already (a passkey) keeps the
    session, its token and allauth's row of it: the login starts anew, and the
    token with it. The account comes first here too (``user.services.logins``):
    its ``last_login`` is saved by the receiver before this one."""
    session_key, now = request.session.session_key, timezone.now()
    date_token(session_key, now)
    UserSession.objects.filter(session_key=session_key).update(created_at=now)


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


@receiver(session_row_changing, dispatch_uid="user.hold_login")
def hold_login(sender, session, **kwargs):
    """What comes before the session's row (``user.services.logins``)."""
    logins.hold_account_of(session)
    list(
        LoginToken.objects.select_for_update()
        .filter(session_key=session.session_key)
        .values_list("pk")
    )


@receiver(session_key_changed, dispatch_uid="user.follow_session_key")
def follow_session_key(sender, session, former, **kwargs):
    """A customer's session under a new key keeps its API token, and its row
    in the list of the customer's sessions."""
    for model in (LoginToken, UserSession):
        model.objects.filter(session_key=former).update(
            session_key=session.session_key
        )


@receiver(user_logged_out, dispatch_uid="user.clear_up_on_logout")
def clear_up_on_logout(sender, request, **kwargs):
    """Django sends the signal while the session is still there. Its user may
    be none: a deactivated customer signs out too."""
    if SESSION_KEY in request.session:
        logins.hold_account_of(request.session)
    keys = [request.session.session_key]
    logins.clear_up(keys)
    logins.forget_session_devices(keys)


@receiver(user_logged_out, dispatch_uid="user.log_auth_logout")
def log_auth_logout(sender, request, user, **kwargs):
    logger.info(
        "Auth: logout",
        extra={
            "user_id": getattr(user, "pk", None),
            "path": getattr(request, "path", None),
        },
    )


def broadcast_force_logout(user) -> None:
    """Queue the force.logout push to the user's WebSocket group.

    The push runs on Celery after the commit (``user.tasks.
    push_force_logout``), so a channel layer that fails or stops answering
    never turns the saved change into an error (#673). The tokens are
    already revoked by the caller. ``dispatch_on_commit`` pins the schema
    active now, which the task's group name is built from.
    """
    dispatch_on_commit(tasks.push_force_logout, [user.pk, time.time()])


@receiver(
    [password_changed, password_set],
    dispatch_uid="user.revoke_knox_tokens_on_password_change",
)
def revoke_knox_tokens_on_password_change(request, user, **kwargs):
    """
    Revoke all Knox access tokens and push devices when the user changes
    their password, or sets a first one.
    ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE = True handles allauth sessions;
    this ensures Knox tokens (used for REST API + WebSocket) are also
    invalidated so any active API clients lose access immediately.
    """
    ended = logins.end_app_access(user)
    logger.info(
        "Ended app access after password change",
        extra={"user_id": user.pk, **ended},
    )
    broadcast_force_logout(user)


@receiver(
    password_reset, dispatch_uid="user.revoke_knox_tokens_on_password_reset"
)
def revoke_knox_tokens_on_password_reset(request, user, **kwargs):
    """
    Revoke all Knox access tokens and push devices after a forgot-password
    reset. password_changed covers in-session changes; this covers the
    email-link/code reset path where the user is not logged in and
    ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE does not apply.
    """
    ended = logins.end_app_access(user)
    logger.info(
        "Ended app access after password reset",
        extra={"user_id": user.pk, **ended},
    )
    broadcast_force_logout(user)


@receiver(email_changed, dispatch_uid="user.end_other_logins_on_email_change")
def end_other_logins_on_email_change(
    request, user, from_email_address, to_email_address, **kwargs
):
    """
    End every other login when the user changes their primary email.

    A changed email is equivalent to a changed identity: whoever signed in
    under the old address signs in again. The session that made the change
    has just proven the new one, so it goes on, with a new API token on its
    answer (``user.services.logins``). Choosing the address that is primary
    already changes nothing.
    """
    if from_email_address == to_email_address:
        return
    ended = logins.keep_only_this_login(request, user)
    logger.info(
        "Ended the other logins after email change",
        extra={
            "user_id": user.pk,
            **ended,
            "from_email": str(from_email_address),
            "to_email": str(to_email_address),
        },
    )


@receiver(
    post_save,
    sender=User,
    dispatch_uid="user.forget_devices_of_a_deactivated_account",
)
def forget_devices_of_a_deactivated_account(sender, instance, **kwargs):
    """A deactivated account signs in nowhere, so no device of theirs gets
    its notices, then or if it is activated again. Staff accounts live in
    ``public``, which has no table of devices. The schema answers that: on
    the platform host ``bound_tenant()`` is the real public row."""
    if (
        not instance.is_active
        and db.connection.schema_name != get_public_schema_name()
    ):
        logins.forget_devices(instance)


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
            picture_url = (
                "https://graph.facebook.com/"
                f"{settings.META_GRAPH_API_VERSION}/"
                f"{sociallogin.account.uid}/picture?type=large"
            )
        case "google":
            picture_url = sociallogin.account.extra_data.get("picture")
        case _:
            logger.warning("Unsupported social provider: %s", provider)

    if picture_url:
        # Dispatch after the transaction commits, when the signup runs in
        # one (the headless signup form), so the worker can always read the
        # new user row; with none (a provider's callback) it goes at once.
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
# A profile photo goes with the account: Django deletes rows, never files
# (``user.services.photo_removal``). A replaced one is recorded by
# ``UserAccount.save``.
# ---------------------------------------------------------------------------


@receiver(
    pre_delete, sender=User, dispatch_uid="user.remove_deleted_account_photo"
)
def remove_deleted_account_photo(sender, instance, **kwargs):
    # The stored name, read under the row's lock, not the instance's: a photo
    # uploaded since the instance was loaded goes too.
    name = (
        User.objects.select_for_update(no_key=True)
        .filter(pk=instance.pk)
        .values_list("image", flat=True)
        .first()
    )
    if name:
        photo_removal.record_photo_removal(name)
    # Whatever is recorded, not this photo alone: one the account replaced
    # earlier may still wait for the daily run.
    if PhotoRemoval.objects.exists():
        dispatch_on_commit(tasks.remove_profile_photos)


# ---------------------------------------------------------------------------
# Guest newsletter subscriptions and guest orders follow the address to its
# account, but only once the account has PROVEN it owns the address, and the
# proof decides what else the account keeps (``user.services.mailbox_proof``).
# A guest row carries its subscriber's consent record, an order its buyer's
# name, address and phone.
# ---------------------------------------------------------------------------


@receiver(email_confirmed, dispatch_uid="user.address_proven")
def address_proven(sender, request, email_address, **kwargs):
    mailbox_proof.on_address_verified(request, email_address)


@receiver(password_reset, dispatch_uid="user.reset_proves_address")
def reset_proves_address(sender, request, user, **kwargs):
    mailbox_proof.on_password_reset(request, user)


@receiver(email_added, dispatch_uid="user.record_address_added")
def record_address_added(sender, request, user, email_address, **kwargs):
    mailbox_proof.record_address_added(request, email_address)


@receiver(user_signed_up, dispatch_uid="user.mark_session_signed_up")
def mark_session_signed_up(sender, request, user, **kwargs):
    """The session's first signed-in answer says it created the account
    (``user.signup``), and the session's proof of its address ends
    nothing (``user.services.mailbox_proof``). allauth sends the signal
    without a request when an account is made outside a request (a
    management command)."""
    if request is not None:
        mark_signed_up(request, user)
        mailbox_proof.record_signup(request, user)
