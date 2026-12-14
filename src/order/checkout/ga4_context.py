"""The shopper's Google Analytics identity, kept on the order.

The storefront's GA tag knows a client id (and, in a session, a session id)
that only the browser can read. A purchase sent from the server
(``ga4_mp``, `Measurement Protocol`_) reports under the same client, so GA4
joins it to the shopper's visit; a server that made one up would report a
visitor who never came. The storefront sends them at order creation, and only
for a shopper who accepted analytics cookies, so an order placed without
consent has no context and nothing is sent for it.

Stored on ``order.metadata['ga4']`` beside ``metadata['meta']`` and as
personal data (``Order.PERSONAL_METADATA``: a client id is a browser
identifier). ``ga4_mp.services`` is the reader.

.. _Measurement Protocol: https://developers.google.com/analytics/devguides/collection/protocol/ga4/reference
"""

from __future__ import annotations

from typing import NotRequired, TypedDict

#: The ID the GA tag writes to the ``_ga`` cookie, without its ``GA1.1.``
#: prefix: two numbers joined by a dot (a random 32-bit integer and the
#: first visit's timestamp in seconds). ``[0-9]``, never ``\d``, which also
#: matches the digits of other scripts. ``(?!\n)$``, not ``$``: Python's ``$``
#: also matches before a trailing newline, and this pattern is the one the
#: OpenAPI schema hands the storefront's JavaScript, where both agree.
CLIENT_ID_PATTERN = r"^[0-9]{1,15}\.[0-9]{1,15}(?!\n)$"
CLIENT_ID_MAX_LENGTH = 31

#: The session's start as a timestamp in seconds. The Measurement Protocol
#: wants "a positive number" matching ``^\d+$`` (`reference`).
SESSION_ID_PATTERN = r"^[1-9][0-9]{0,14}(?!\n)$"
SESSION_ID_MAX_LENGTH = 15


class Ga4Context(TypedDict):
    """What ``POST /order``'s ``ga4`` object holds once validated."""

    client_id: str
    session_id: NotRequired[str]
    ad_user_data: bool
    ad_personalization: bool
