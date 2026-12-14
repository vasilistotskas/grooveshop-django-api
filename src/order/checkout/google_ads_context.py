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
personal data (``Order.PERSONAL_METADATA``: a click id identifies a visit).
``google_ads_dm.services`` is the reader.

.. _Data Manager API: https://developers.google.com/data-manager/api/devguides/events/google-ads/online/send-events
"""

from __future__ import annotations

from typing import NotRequired, TypedDict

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
