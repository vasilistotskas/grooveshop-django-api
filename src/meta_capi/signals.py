"""Signal receivers that translate domain events into CAPI dispatches.

Hooks (intentionally narrow):
* ``order.signals.order_paid``      → Purchase (online payments — the
  provider webhook confirms the charge seconds after checkout). Offline
  orders are ignored here so switching CAPI on between placement and
  the courier's remittance cannot send the purchase days late beside
  the pixel's.
* ``order.signals.order_created``   → InitiateCheckout (server-leg),
  plus Purchase for OFFLINE pay-ways (COD): the confirmation page is
  the conversion — no webhook ever fires at purchase time (the ACS
  COD reconcile emits ``order_paid`` days later at cash remittance,
  and BoxNow COD has no reconcile at all).
* ``order.signals.order_refunded``  → Refund (custom)
* ``allauth.account.signals.user_signed_up`` → CompleteRegistration
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from allauth.account.signals import user_signed_up
from django.dispatch import receiver
from djmoney.money import Money

from core.client_ip import edge_client_ip
from core.utils.i18n import resolve_request_language
from core.utils.tenant_urls import get_tenant_frontend_url
from meta_capi.tasks import (
    dispatch_complete_registration_event,
    schedule_initiate_checkout,
    schedule_purchase,
    schedule_refund,
)
from order.signals import order_created, order_paid, order_refunded
from tenant.celery import dispatch_on_commit

logger = logging.getLogger(__name__)

# Storefront → Django signup consent contract (django #1052):
# the storefront signup proxy sets these headers only when the visitor's
# consent cookie enables ``ad_storage``.
CONSENT_ADS_HEADER = "HTTP_X_CONSENT_ADS"
META_FBP_HEADER = "HTTP_X_META_FBP"
META_FBC_HEADER = "HTTP_X_META_FBC"
META_EVENT_ID_HEADER = "HTTP_X_META_EVENT_ID"


def _parse_uuid_event_id(raw: Any) -> str | None:
    """Return the canonical UUID string when *raw* parses as a UUID, else
    ``None``."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        return str(uuid.UUID(candidate))
    except ValueError:
        return None


@receiver(order_paid, dispatch_uid="meta_capi.send_purchase")
def _on_order_paid(sender: Any, order: Any, **kwargs: Any) -> None:
    pay_way = getattr(order, "pay_way", None)
    if pay_way is None or not pay_way.is_offline_settlement:
        schedule_purchase(order.id)


@receiver(order_created, dispatch_uid="meta_capi.send_initiate_checkout")
def _on_order_created(sender: Any, order: Any, **kwargs: Any) -> None:
    schedule_initiate_checkout(order.id)

    # Offline pay-ways (COD): dispatch Purchase at confirmation time —
    # matching the browser pixel leg on the success page so Meta
    # dedups the pair via the shared event_id within its window.
    # Consent + kill-switch gating happens inside the task
    # (``should_dispatch_for_order``), so admin-created orders and
    # consent-declined shoppers are excluded there.
    pay_way = getattr(order, "pay_way", None)
    if pay_way is not None and pay_way.is_offline_settlement:
        logger.debug(
            "Scheduling offline-payway Purchase for order %s", order.id
        )
        schedule_purchase(order.id)


@receiver(order_refunded, dispatch_uid="meta_capi.send_refund")
def _on_order_refunded(
    sender: Any, order: Any, amount: Money, refund: Any, **kwargs: Any
) -> None:
    """One Refund event per REFUND row of the ledger (``refund``), which
    every sender of ``order_refunded`` passes."""
    schedule_refund(order.id, refund.pk, amount.amount)


@receiver(user_signed_up, dispatch_uid="meta_capi.send_complete_registration")
def _on_user_signed_up(
    sender: Any, request: Any, user: Any, **kwargs: Any
) -> None:
    """allauth fires this for every signup path (email, social).

    The request carries the storefront signup proxy's consent and Meta
    headers (``CONSENT_ADS_HEADER``, ``META_FBP_HEADER``,
    ``META_FBC_HEADER``, ``META_EVENT_ID_HEADER`` — django #1052), plus
    the UA and the edge-vouched IP. Without those, EMQ on registration
    drops enough that the event is barely useful — so we read them here
    rather than letting the Celery task figure it out cold.
    """
    # Gate on ad-storage consent: without ``X-Consent-Ads: granted`` from
    # the storefront signup proxy we must NOT send the registrant's PII to
    # Meta (G0199, django #1052). Fail closed: no request (e.g. programmatic
    # signup) means no consent signal, so we skip the dispatch entirely.
    if request is None:
        return

    meta = getattr(request, "META", {}) or {}
    if (meta.get(CONSENT_ADS_HEADER) or "").strip().lower() != "granted":
        return

    fbp = (meta.get(META_FBP_HEADER) or "").strip()
    fbc = (meta.get(META_FBC_HEADER) or "").strip()
    event_id = _parse_uuid_event_id(meta.get(META_EVENT_ID_HEADER))

    # The visitor our Cloudflare edge vouched for, or no IP at all. Without
    # ``X-Origin-Verify`` the address is the caller's choice (Nuxt relays
    # its ``CF-Connecting-IP`` as ``X-Real-IP``), and the peer
    # ``client_ip_or_peer`` would fall back to is a proxy. Meta asks for the
    # browser's real address and does not require one, so it is omitted.
    ip_addr = edge_client_ip(request)
    ua = meta.get("HTTP_USER_AGENT", "") or ""
    # The store's signup page: Meta needs an event_source_url for a
    # website event, and the signup arrives through the storefront's proxy,
    # which forwards no Referer.
    event_source_url = get_tenant_frontend_url(
        "/account/signup", language=resolve_request_language(request)
    )

    # Wrapped in on_commit so the worker sees the committed user row.
    # The allauth signup flow runs inside an atomic block; dispatching
    # before commit means the worker can hit User.DoesNotExist on a
    # fast Celery node.
    dispatch_on_commit(
        dispatch_complete_registration_event,
        [user.id],
        {
            "fbp": fbp or None,
            "fbc": fbc or None,
            "client_ip_address": ip_addr,
            "client_user_agent": ua or None,
            "event_source_url": event_source_url,
            "event_id": event_id,
        },
    )
