"""What a storefront request says about its visitor, for the Conversions API.

The storefront's server sets these headers, and only for a visitor whose
saved cookie decision grants ``ad_storage`` (``adConsentHeaders`` in its
``server/utils/metaCapi.ts``, django #1052). The signup receiver, the product view endpoint and the cart
writes all read them here, so consent has one rule: anything but
``X-Consent-Ads: granted`` sends nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from django.http import HttpRequest

from core.client_ip import edge_client_ip

CONSENT_ADS_HEADER = "HTTP_X_CONSENT_ADS"
META_FBP_HEADER = "HTTP_X_META_FBP"
META_FBC_HEADER = "HTTP_X_META_FBC"
META_EVENT_ID_HEADER = "HTTP_X_META_EVENT_ID"

# A UUID, hyphenated or not (the pixel's ids drop the hyphens). It is
# passed on exactly as sent: Meta pairs the browser and server events by
# comparing the two strings.
_EVENT_ID = re.compile(
    r"[0-9a-f]{32}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class VisitorContext:
    fbp: str | None
    fbc: str | None
    client_ip_address: str | None
    client_user_agent: str | None
    event_id: str | None


def visitor_context(request: HttpRequest) -> VisitorContext | None:
    """The visitor of *request*, or ``None`` without ad consent."""
    meta = request.META
    if (meta.get(CONSENT_ADS_HEADER) or "").strip().lower() != "granted":
        return None
    event_id = (meta.get(META_EVENT_ID_HEADER) or "").strip()
    return VisitorContext(
        fbp=(meta.get(META_FBP_HEADER) or "").strip() or None,
        fbc=(meta.get(META_FBC_HEADER) or "").strip() or None,
        # The visitor our Cloudflare edge vouched for, or no IP at all.
        # Without ``X-Origin-Verify`` the address is the caller's choice
        # (Nuxt relays its ``CF-Connecting-IP`` as ``X-Real-IP``), and the
        # peer ``client_ip_or_peer`` would fall back to is a proxy. Meta
        # does not require one, so it is omitted.
        client_ip_address=edge_client_ip(request),
        client_user_agent=meta.get("HTTP_USER_AGENT") or None,
        event_id=event_id if _EVENT_ID.fullmatch(event_id) else None,
    )
