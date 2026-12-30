"""One store, recipient and browser. Only ids cross the broker."""

import json
import logging
from http import HTTPStatus

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _
from py_vapid import Vapid02
from pywebpush import WebPusher
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from core import retry
from core.utils import tenant_urls
from notification.devices import service_host
from notification.enum import WEB_PUSH_TYPES, NotificationTypeEnum
from notification.models import NotificationUser, PushSubscription
from tenant import features, membership

logger = logging.getLogger(__name__)
MAX_ENCRYPTED_BYTES = 4096

# The locker message contains the address. These carrier notifications
# also supply only Greek in the app, even for an English subscription.
_CARRIER_TITLES = {
    NotificationTypeEnum.BOXNOW_PARCEL_AT_LOCKER: _(
        "Your parcel is ready for collection at the locker."
    ),
    NotificationTypeEnum.BOXNOW_PARCEL_DELIVERED: _(
        "Your parcel has been collected."
    ),
    NotificationTypeEnum.ACS_OUT_FOR_DELIVERY: _(
        "Your parcel is out for delivery."
    ),
}


def _payload(notice, language: str, navigate: str) -> bytes | None:
    with translation.override(language):
        if notice.notification_type in _CARRIER_TITLES:
            title = str(_CARRIER_TITLES[notice.notification_type])
        else:
            title = (
                notice.translations.filter(language_code=language)
                .values_list("title", flat=True)
                .first()
            )
    if not title:
        return None
    return json.dumps(
        {
            "web_push": 8030,
            "notification": {
                "title": title,
                "body": "",
                "lang": language,
                "tag": str(notice.pk),
                "navigate": navigate,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()


def _post(device, payload, store, host, origin):
    encrypted = WebPusher(
        {
            "endpoint": device.endpoint,
            "keys": {"p256dh": device.p256dh, "auth": device.auth},
        }
    ).encode(payload)["body"]
    if len(encrypted) > MAX_ENCRYPTED_BYTES:
        logger.error("Push too large store=%s host=%s", store.schema_name, host)
        return None
    signer = Vapid02.from_pem(store.vapid_private_key.encode())
    headers = signer.sign({"aud": f"https://{host}", "sub": origin})
    headers.update(
        {
            "TTL": str(settings.PUSH_TTL_SECONDS),
            "Urgency": settings.PUSH_URGENCY,
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
        }
    )
    try:
        return requests.post(
            device.endpoint,
            data=encrypted,
            headers=headers,
            allow_redirects=False,
            timeout=settings.PUSH_TIMEOUT,
        )
    except retry.TRANSIENT_HTTP_ERRORS:
        # Never pass the provider's URL-bearing exception to Celery.
        raise requests.ConnectionError("Push service unavailable") from None
    except requests.RequestException:
        logger.error(
            "Push request failed store=%s host=%s", store.schema_name, host
        )
        return None


def _retry_delay(value: str) -> float | None:
    try:
        return Retry(
            retry_after_max=settings.PUSH_RETRY_AFTER_MAX_SECONDS
        ).parse_retry_after(value)
    except InvalidHeader, ValueError, OverflowError:
        return None


@transaction.atomic
def deliver(recipient_uuid: str, device_id: int) -> float | None:
    """Hold ownership through the POST so a sign-out cannot race a send."""
    store = membership.bound_tenant()
    if (
        not store
        or not store.vapid_private_key
        or store.is_suspended
        or not features.feature_on("web_push")
    ):
        return None
    recipient = (
        NotificationUser.objects.select_related("notification")
        .filter(uuid=recipient_uuid, user__is_active=True)
        .first()
    )
    if (
        not recipient
        or recipient.notification.notification_type not in WEB_PUSH_TYPES
    ):
        return None
    device = (
        PushSubscription.objects.select_for_update()
        .filter(pk=device_id, account_id=recipient.user_id)
        .first()
    )
    if not device:
        return None
    host = service_host(device.endpoint)
    if not host:
        return None
    domain = store.get_primary_domain()
    if not domain:
        return None
    origin = f"https://{domain.domain}"
    navigate = tenant_urls.get_tenant_frontend_url(
        recipient.notification.link, language=device.language
    )
    if navigate != origin and not navigate.startswith(origin + "/"):
        return None
    payload = _payload(recipient.notification, device.language, navigate)
    if not payload:
        return None
    response = _post(device, payload, store, host, origin)
    if response is None:
        return None
    status = response.status_code
    if 200 <= status < 300:
        device.last_delivered = timezone.now()
        device.save(update_fields=["last_delivered"])
    elif status in (HTTPStatus.NOT_FOUND, HTTPStatus.GONE):
        device.delete()
    elif status == HTTPStatus.TOO_MANY_REQUESTS or 500 <= status < 600:
        delay = _retry_delay(response.headers.get("Retry-After", ""))
        if delay is not None:
            return delay
        raise requests.HTTPError(f"Push service status {status}")
    else:
        logger.error(
            "Push refused store=%s host=%s status=%s",
            store.schema_name,
            host,
            status,
        )
    return None
