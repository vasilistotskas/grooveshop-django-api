"""Service-layer helpers for creating notifications.

Keeps translation/fan-out boilerplate out of individual Celery tasks —
callers describe *what* a notification says in each locale and the
service handles the Notification + translations + NotificationUser
choreography. The NotificationUser create triggers the WebSocket
dispatch chain via the ``notification.signals.handle_notification_created``
post-save handler, so the caller does not need to worry about real-time
delivery.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.db import IntegrityError, transaction

from core.utils.tenant_urls import validate_storefront_path
from notification import tasks
from notification.enum import (
    WEB_PUSH_TYPES,
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationPriorityEnum,
)
from notification.models.notification import Notification
from notification.models.push import PushSubscription
from notification.models.user import NotificationUser
from tenant import celery as tenant_celery
from tenant import features, membership
from tenant.celery import dispatch_key
from tenant.customer_accounts import refuses_customer

logger = logging.getLogger(__name__)

_DISPATCH_NAMESPACE = "notification"


def supported_notification_languages() -> list[str]:
    """Return the language codes configured for parler.

    Exposed at module level so callers (Celery tasks, tests) can build
    their ``translations`` dicts against the same source of truth the
    service uses for filtering.
    """
    return [
        lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
    ]


@transaction.atomic
def create_user_notification(
    user: AbstractBaseUser,
    *,
    translations: dict[str, dict[str, str]],
    kind: str = NotificationKindEnum.INFO,
    category: str = NotificationCategoryEnum.SYSTEM,
    priority: str = NotificationPriorityEnum.NORMAL,
    notification_type: str = "",
    link: str = "",
    distinct_by: object = None,
) -> NotificationUser | None:
    """Create a notification for a single user with multi-locale content.

    Returns ``None`` and writes nothing for a shopper of a store with
    customer accounts off (``tenant.customer_accounts``): no sign-in that
    could show it is accepted there, and a notification kept for later
    would greet the shopper as a backlog if the store turned accounts
    back on. Every in-app notification is written here, so this is the
    one place that holds.

    ``translations`` is a mapping ``{language_code: {"title": ..., "message": ...}}``.
    Locales present in ``PARLER_LANGUAGES[SITE_ID]`` but absent from the
    caller's dict fall back to the ``en`` entry, then ``el`` — silent blank
    rows are never written.
    Extra keys in ``translations`` that are not in ``PARLER_LANGUAGES`` are
    ignored so callers can pass a larger dict without environment coupling.

    Wrapped in an atomic block so a partial translation-save failure
    cannot leak a half-populated Notification row.

    ``link`` is a locale-neutral storefront path (build it with
    ``core.utils.tenant_urls.storefront_path``). It is validated here
    because ``objects.create`` never runs the field's validators, and
    this is the one write path every task goes through.

    Inside a task the notification is written once per dispatch: its
    ``dispatch_key`` is made of the task id, the user, the
    ``notification_type``, the ``link`` and ``distinct_by``
    (``tenant.celery.dispatch_key``), and is unique. That is what the
    notification is about, not its words, so a copy that renders it
    differently (a product renamed, a catalogue changed between the copies)
    is still the same notification. Another copy of the task (a retry, a
    message delivered again, the sweep's copy of a publish) gets back the
    row the first one wrote, or ``None`` when the user has removed it since,
    and the live push that follows a new row is not queued again. A copy
    that runs at the same moment waits on the unique index for the first to
    commit.

    ``distinct_by`` tells apart the notifications one task writes to one
    user with the same type and link (the liker of a comment): without it
    the second of them is taken for a copy of the first and not written.
    """
    if refuses_customer(user):
        return None
    if link:
        validate_storefront_path(link)
    key = dispatch_key(
        _DISPATCH_NAMESPACE, user.pk, notification_type, link, distinct_by
    )
    try:
        with transaction.atomic():
            notification = Notification.objects.create(
                kind=kind,
                category=category,
                priority=priority,
                notification_type=notification_type,
                link=link,
                dispatch_key=key,
            )
    except IntegrityError:
        # A copy of this dispatch only when a row holds its key; any other
        # violation is the real failure and is raised as it is.
        if (
            key is None
            or not Notification.objects.filter(dispatch_key=key).exists()
        ):
            raise
        return NotificationUser.objects.filter(
            user=user, notification__dispatch_key=key
        ).first()

    supported = supported_notification_languages()
    # Fallback chain used when a locale has no entry in the caller's
    # ``translations`` dict.  "en" is tried first; if absent, "el" is used.
    _fallback_keys = ["en", "el"]

    for code in supported:
        entry = translations.get(code) or next(
            (translations[k] for k in _fallback_keys if k in translations),
            None,
        )
        if entry is None:
            continue
        title = entry.get("title", "")
        message = entry.get("message", "")
        # Skip if the resolved entry is also empty — nothing useful to write.
        if not title and not message:
            continue
        notification.set_current_language(code)
        notification.title = title
        notification.message = message
        notification.save()

    recipient = NotificationUser.objects.create(
        user=user, notification=notification
    )
    if notification_type in WEB_PUSH_TYPES:
        devices = list(
            PushSubscription.objects.filter(account=user).values_list(
                "pk", flat=True
            )
        )
        if devices and features.feature_on("web_push"):
            store = membership.bound_tenant()
            if store and not store.has_vapid_pair:
                # Here, where a notice passes once, and not in the task of
                # each device.
                logger.error(
                    "Push without a key pair store=%s", store.schema_name
                )
                return recipient
            for device_id in devices:
                tenant_celery.dispatch_on_commit(
                    tasks.send_web_push, [str(recipient.uuid), device_id]
                )
    return recipient
