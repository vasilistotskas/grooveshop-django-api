"""Send one notification to one of its recipient's devices.

Only ids cross the broker, and everything is read and checked when the task
runs, the device's login among it: the session that added it must still sign
its customer in, so a login that ended unannounced (an expired session) gets
nothing either. No transaction or lock is held while the push service
answers: the database ends a session that stays idle in one
(``settings.database``) before the service's timeouts run out. So a notice
already on its way when its login ends still arrives. What the answer then writes names
the device by id, and another account that subscribes the same endpoint gets
a new id (``notification.devices.subscribe``): an answer never touches a
device that has changed hands.
"""

import json
import logging
import math
import time
from http import HTTPStatus

import requests
from django.conf import settings
from django.db.models import OuterRef, Subquery
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _
from py_vapid import Vapid02
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

# pywebpush imports aiohttp; only the worker that sends needs it.
lazy from pywebpush import WebPusher

from core import retry
from core.api.tokens import live_sessions, session_data_signs_in
from core.utils import tenant_urls
from notification.devices import push_service_name, service_host
from notification.enum import WEB_PUSH_TYPES, NotificationTypeEnum
from notification.models import NotificationUser, PushSubscription
from tenant import features, membership

logger = logging.getLogger(__name__)

#: How long the VAPID token of a request is good for. RFC 8292 caps it at 24
#: hours, which a push service whose clock is behind ours reads as more.
VAPID_LIFETIME_SECONDS = 12 * 60 * 60

#: The least wait before another try; a 429 that names none gets the longer
#: one. A wait the service did not name doubles with each try.
RETRY_DELAY_SECONDS = 10
THROTTLED_RETRY_DELAY_SECONDS = 60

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


class _NoRedirectSession(requests.Session):
    """A redirect is an answer like any other here. ``requests`` reads a
    3xx's whole body to build the next request, also when told not to follow
    it, so it must not see one."""

    def get_redirect_target(self, resp):
        return None


def _post(device, payload, store, host, origin, *, ttl: int):
    """The answer's status and headers. Its body is never read: the service
    is whatever address the browser named."""
    encrypted = WebPusher(
        {
            "endpoint": device.endpoint,
            "keys": {"p256dh": device.p256dh, "auth": device.auth},
        }
    ).encode(payload)["body"]
    signer = Vapid02.from_pem(store.vapid_private_key.encode())
    headers = signer.sign(
        {
            "aud": f"https://{host}",
            "sub": origin,
            "exp": int(time.time()) + VAPID_LIFETIME_SECONDS,
        }
    )
    headers.update(
        {
            "TTL": str(ttl),
            "Urgency": settings.PUSH_URGENCY,
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
        }
    )
    try:
        with _NoRedirectSession() as session:
            response = session.post(
                device.endpoint,
                data=encrypted,
                headers=headers,
                allow_redirects=False,
                timeout=settings.PUSH_TIMEOUT,
                stream=True,
            )
            response.close()
            return response
    except retry.TRANSIENT_HTTP_ERRORS:
        # Never pass the provider's URL-bearing exception to Celery.
        raise requests.ConnectionError("Push service unavailable") from None
    except requests.RequestException:
        logger.error(
            "Push request failed store=%s service=%s",
            store.schema_name,
            push_service_name(host),
        )
        return None


def _asked_delay(value: str) -> float | None:
    """The seconds a ``Retry-After`` asks for; None without a readable one."""
    try:
        # A wait past the notice's lifetime only has to read as past it.
        return Retry(
            retry_after_max=settings.PUSH_TTL_SECONDS + 1
        ).parse_retry_after(value)
    except InvalidHeader, ValueError, OverflowError:
        return None


def _seconds_left(recipient) -> float:
    """A notice lives ``PUSH_TTL_SECONDS`` from its creation, however late
    a try to send it runs."""
    age = (timezone.now() - recipient.created_at).total_seconds()
    return settings.PUSH_TTL_SECONDS - age


def deliver(
    recipient_uuid: str, device_id: int, attempt: int
) -> tuple[int, float] | None:
    """Send it. A service that could not take it now answers with its status
    and the seconds to wait before try ``attempt + 1``; else ``None``."""
    store = membership.bound_tenant()
    # A staging refresh blanks the key pair with the other credentials, under
    # notices already queued; a later one is not queued
    # (``notification.services``).
    if (
        not store
        or not store.has_vapid_pair
        or store.is_suspended
        or not features.feature_on("web_push")
    ):
        return None
    recipient = (
        NotificationUser.objects.select_related("notification", "user")
        .filter(uuid=recipient_uuid)
        .first()
    )
    if (
        not recipient
        or recipient.notification.notification_type not in WEB_PUSH_TYPES
    ):
        return None
    device = (
        PushSubscription.objects.filter(
            pk=device_id, account_id=recipient.user_id
        )
        .annotate(
            session_data=Subquery(
                live_sessions()
                .filter(session_key=OuterRef("session_key"))
                .values("session_data")[:1]
            )
        )
        .first()
    )
    # The rule a request is let in by, so the login is read at every try.
    if not device or not session_data_signs_in(
        device.session_data, recipient.user
    ):
        return None
    host = service_host(device.endpoint)
    if not host:
        return None
    domain = store.get_primary_domain()
    if not domain:
        logger.error("Push without a domain store=%s", store.schema_name)
        return None
    payload = _payload(
        recipient.notification,
        device.language,
        tenant_urls.get_tenant_frontend_url(
            recipient.notification.link, language=device.language
        ),
    )
    if not payload:
        return None
    left = _seconds_left(recipient)
    if left <= 0:
        logger.info(
            "Push dropped store=%s: its lifetime ended", store.schema_name
        )
        return None
    response = _post(
        device,
        payload,
        store,
        host,
        f"https://{domain.domain}",
        ttl=math.ceil(left),
    )
    if response is None:
        return None
    status = response.status_code
    row = PushSubscription.objects.filter(pk=device.pk)
    if 200 <= status < 300:
        row.update(last_delivered=timezone.now())
    elif status in (HTTPStatus.NOT_FOUND, HTTPStatus.GONE):
        row.delete()
    elif status == HTTPStatus.TOO_MANY_REQUESTS or 500 <= status < 600:
        asked = _asked_delay(response.headers.get("Retry-After", ""))
        if asked is None:
            first = (
                THROTTLED_RETRY_DELAY_SECONDS
                if status == HTTPStatus.TOO_MANY_REQUESTS
                else RETRY_DELAY_SECONDS
            )
            wait = first * 2**attempt
        else:
            wait = max(asked, RETRY_DELAY_SECONDS)
        if wait < _seconds_left(recipient):
            return status, wait
        logger.info(
            "Push dropped store=%s status=%s: its lifetime ends first",
            store.schema_name,
            status,
        )
    else:
        logger.error(
            "Push refused store=%s service=%s status=%s",
            store.schema_name,
            push_service_name(host),
            status,
        )
    return None
