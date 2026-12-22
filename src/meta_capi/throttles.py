"""The meta_capi app's throttle, built on ``core.api.throttling``."""

from __future__ import annotations

from core.api.throttling import VisitorRateThrottle


class ViewContentThrottle(VisitorRateThrottle):
    """Product views reported per visitor, signed in or not: the
    storefront's server forwards who is looking (``core.client_ip``)."""

    scope = "meta_view_content"
