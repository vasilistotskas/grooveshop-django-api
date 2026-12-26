"""Signal receivers that translate domain events into CAPI dispatches.

Hooks (intentionally narrow):
* ``order.signals.order_paid``      → Purchase (online payments — the
  provider webhook confirms the charge seconds after checkout). An order
  placed offline is ignored here so switching CAPI on between placement
  and the courier's remittance cannot send the purchase days late beside
  the pixel's; what decides is how the order was placed
  (``Order.placed_offline``), not its pay way now.
* ``order.signals.order_created``   → InitiateCheckout (server-leg),
  plus Purchase for an order placed offline (COD): the confirmation page is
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

from core.utils.i18n import resolve_request_language
from core.utils.tenant_urls import get_tenant_frontend_url
from meta_capi.request_context import visitor_context
from meta_capi.services import is_capi_enabled
from meta_capi.tasks import (
    dispatch_complete_registration_event,
    schedule_initiate_checkout,
    schedule_purchase,
    schedule_refund,
)
from order.signals import order_created, order_paid, order_refunded
from tenant.celery import dispatch_on_commit
from user.signup import mark_reported_to_meta

logger = logging.getLogger(__name__)


@receiver(order_paid, dispatch_uid="meta_capi.send_purchase")
def _on_order_paid(sender: Any, order: Any, **kwargs: Any) -> None:
    if not order.placed_offline:
        schedule_purchase(order.id)


@receiver(order_created, dispatch_uid="meta_capi.send_initiate_checkout")
def _on_order_created(sender: Any, order: Any, **kwargs: Any) -> None:
    schedule_initiate_checkout(order.id)

    # Orders placed offline (COD): dispatch Purchase at confirmation time —
    # matching the browser pixel leg on the success page so Meta
    # dedups the pair via the shared event_id within its window.
    # Consent + kill-switch gating happens inside the task
    # (``should_dispatch_for_order``), so admin-created orders and
    # consent-declined shoppers are excluded there.
    if order.placed_offline:
        logger.debug(
            "Scheduling Purchase of an order placed offline: %s", order.id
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
    """allauth fires this for every signup path (email, passkey, social).

    The request that made the account carries the storefront proxy's consent
    and Meta headers (``meta_capi.request_context``, django #1052): for a
    sign-up that needs a code, the one that entered it. Without those, EMQ
    on registration drops enough that the event is barely useful — so
    we read them here rather than letting the Celery task figure it out
    cold.

    The event's id is made here and told to the browser with the answer that
    signs the new customer in (``user.signup``), so the pixel's event and
    this one are always a pair.
    """
    # Gate on ad-storage consent: without ``X-Consent-Ads: granted`` from
    # the storefront's proxy we must NOT send the registrant's PII to
    # Meta (G0199, django #1052). Fail closed: no request (e.g. programmatic
    # signup) means no consent signal, so we skip the dispatch entirely.
    if request is None:
        return

    visitor = visitor_context(request)
    if visitor is None or not is_capi_enabled():
        return

    event_id = uuid.uuid4().hex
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
            "fbp": visitor.fbp,
            "fbc": visitor.fbc,
            "client_ip_address": visitor.client_ip_address,
            "client_user_agent": visitor.client_user_agent,
            "event_source_url": event_source_url,
            "event_id": event_id,
        },
    )
    mark_reported_to_meta(request, user, event_id)
