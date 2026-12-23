"""The shopper's Google Ads click identifier and ad consent, kept on the order.

When a shopper arrives from a Google ad, the storefront's tag holds the click
id (``gclid``, or on iOS ``gbraid`` / ``wbraid``) that only the browser knows.
A purchase sent from the server (``google_ads_dm``, `Data Manager API`_)
carries it as ``adIdentifiers``, so Google Ads credits the click. The
storefront sends the object at order creation, and only for a shopper who
accepted advertising cookies, so an order placed without consent has no
context and nothing is sent for it. A shopper who came without a click has
no id: the context then holds the consent alone, and the order is matched by
the hashed email and phone when ``ad_user_data`` was granted.

Stored on ``order.metadata['google_ads']`` beside ``metadata['ga4']`` and as
personal data (``Order.PERSONAL_METADATA``: a click id identifies a visit),
with the time the order saved it (``saved_at``: the browser's own capture
time is not sent). ``google_ads_dm.services`` and the order admin read it.

.. _Data Manager API: https://developers.google.com/data-manager/api/devguides/events/google-ads/online/send-events
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, NamedTuple, NotRequired, TypedDict

from django.utils import timezone

#: Google's click identifiers are URL-safe: letters, digits, ``_`` and ``-``.
#: Anything else in the field is a corrupted value, refused. ``[...]``, never
#: ``\w``, which also matches the letters of other scripts; ``(?!\n)$``, not
#: ``$``, because Python's ``$`` also matches before a trailing newline, and
#: this pattern is the one the OpenAPI schema hands the storefront's
#: JavaScript, where both agree.
CLICK_ID_PATTERN = r"^[A-Za-z0-9_-]{1,512}(?!\n)$"
CLICK_ID_MAX_LENGTH = 512

#: The three the Data Manager API takes in ``adIdentifiers``, in the order
#: the builder prefers them. At most one is sent: a click carries one, and an
#: order that arrives with several is not refused for it.
CLICK_ID_KEYS: tuple[str, ...] = ("gclid", "gbraid", "wbraid")


class GoogleAdsContext(TypedDict):
    """What ``POST /order``'s ``google_ads`` object holds once validated."""

    gclid: NotRequired[str]
    gbraid: NotRequired[str]
    wbraid: NotRequired[str]
    ad_user_data: bool
    ad_personalization: bool


class ClickId(NamedTuple):
    """The click an order stored."""

    #: ``gclid``, ``gbraid`` or ``wbraid``.
    kind: str
    value: str
    saved_at: datetime | None


def stored_context(context: GoogleAdsContext) -> dict[str, Any]:
    """What ``order.metadata['google_ads']`` holds for a validated request."""
    return {**context, "saved_at": timezone.now().isoformat()}


def click_identifier(context: Mapping[str, Any]) -> dict[str, str]:
    """The one click of *context*: the first of ``gclid``, ``gbraid``,
    ``wbraid`` it holds, else none."""
    for key in CLICK_ID_KEYS:
        if key in context:
            return {key: context[key]}
    return {}


def order_click_id(metadata: Mapping[str, Any]) -> ClickId | None:
    """The click id in an order's ``metadata``, or ``None``: no ad consent,
    no ad click, or erased. ``saved_at`` is ``None`` on an order whose
    context was saved without the time."""
    context = metadata.get("google_ads", {})
    for kind, value in click_identifier(context).items():
        saved_at = context.get("saved_at")
        return ClickId(
            kind,
            value,
            datetime.fromisoformat(saved_at) if saved_at else None,
        )
    return None
