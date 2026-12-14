"""When a paid order's ``purchase`` goes to Google Analytics 4, and what it
holds.

Pure gates and builders: no I/O of their own. The send is ``tasks.py``, so a
slow Google endpoint never blocks a request thread. What is sent and why is
``docs/ga4-measurement-protocol.md``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from core import store_settings
from ga4_mp.models import Ga4MpEventLog
from order.checkout.ga4_context import Ga4Context
from order.models.order import Order
from tenant.credentials import tenant_ga4_api_secret, tenant_ga_tracking_id
from tenant.membership import bound_tenant

ENABLED_SETTING = "GA4_MEASUREMENT_PROTOCOL_ENABLED"

#: A Measurement Protocol measurement ID is the web stream's ``G-`` id. The
#: field also holds a Universal Analytics ``UA-`` property (the tag's), which
#: Measurement Protocol cannot take.
MEASUREMENT_ID_PREFIX = "G-"

#: The ``engagement_time_msec`` of the event. Google asks for "a value that
#: reflects the amount of user engagement time since the preceding event"
#: and shows 100 in every example of its "Send events" page; a purchase sent
#: from the server has no engagement to measure, and an event without the
#: parameter does not count toward the session's engagement.
ENGAGEMENT_TIME_MSEC = 100

#: Google: "Parameter values must be 100 characters or fewer" (standard
#: property). The only free text in a purchase is an item's name.
PARAM_VALUE_MAX_LENGTH = 100

#: The ``consent`` values Google takes (``ad_user_data`` and
#: ``ad_personalization``).
CONSENT_GRANTED = "GRANTED"
CONSENT_DENIED = "DENIED"

#: What the logged payload leaves out: the browser identifiers of the
#: shopper, personal data (``Order.PERSONAL_METADATA``).
_PERSONAL_PAYLOAD_KEYS = ("client_id",)
_PERSONAL_PARAM_KEYS = ("session_id",)


def is_ga4_mp_enabled() -> bool:
    """The store sends its paid orders to GA4: the switch is on and the
    store has a ``G-`` measurement ID and a Measurement Protocol API secret.

    Tenant-only credentials with no platform fallback: an unconfigured store
    is "disabled", not an error, and flipping the switch alone writes
    nothing. Read on every send. A suspended store sends nothing: reporting
    a sale is analytics, which a suspended store is not owed
    (``tenant.celery.run_for_all_tenants``).
    """
    if not store_settings.store_setting(ENABLED_SETTING):
        return False
    if not (
        tenant_ga_tracking_id().startswith(MEASUREMENT_ID_PREFIX)
        and tenant_ga4_api_secret()
    ):
        return False
    tenant = bound_tenant()
    return tenant is not None and not tenant.is_suspended


def ga4_context(order: Order) -> Ga4Context | None:
    """The shopper's GA identity the checkout stored, or ``None`` for an
    order placed without analytics consent
    (``order.checkout.ga4_context``)."""
    return (order.metadata or {}).get("ga4") or None


def _amount(value: Any) -> float:
    return float(value.amount if value is not None else Decimal(0))


def build_purchase_payload(
    order: Order, context: Ga4Context, *, paid_at_micros: int
) -> dict[str, Any]:
    """The request body of the order's ``purchase``.

    ``transaction_id``, ``currency``, ``value`` and ``shipping`` are what the
    storefront's own tag reports on the success page
    (``useCheckoutSuccess``: the order's id, its currency, ``amountDue`` and
    ``shippingPrice``), so Google deduplicates the two on ``transaction_id``
    and the figures agree. Items are the order's lines at the price they
    were sold at.

    ``session_id`` is sent only when the tag had one: the server never makes
    one up. ``timestamp_micros`` is the moment the order was paid.
    """
    params: dict[str, Any] = {
        "transaction_id": str(order.pk),
        "currency": order.amount_due.currency.code.upper(),
        "value": _amount(order.amount_due),
        "tax": float(sum((line.vat for line in order.vat_lines.all()), 0)),
        "shipping": _amount(order.shipping_price),
        "items": [
            {
                "item_id": str(item.product_id),
                "item_name": item.product_name[:PARAM_VALUE_MAX_LENGTH],
                "price": _amount(item.price),
                "quantity": item.quantity,
            }
            for item in order.items.all()
        ],
        "engagement_time_msec": ENGAGEMENT_TIME_MSEC,
    }
    if "session_id" in context:
        params["session_id"] = context["session_id"]

    def consent(granted: bool) -> str:
        return CONSENT_GRANTED if granted else CONSENT_DENIED

    return {
        "client_id": context["client_id"],
        "timestamp_micros": paid_at_micros,
        "consent": {
            "ad_user_data": consent(context["ad_user_data"]),
            "ad_personalization": consent(context["ad_personalization"]),
        },
        "events": [{"name": "purchase", "params": params}],
    }


def loggable_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """*payload* as ``Ga4MpEventLog.payload`` keeps it: without the
    shopper's browser identifiers."""
    kept = {
        key: value
        for key, value in payload.items()
        if key not in _PERSONAL_PAYLOAD_KEYS
    }
    kept["events"] = [
        {
            **event,
            "params": {
                key: value
                for key, value in event["params"].items()
                if key not in _PERSONAL_PARAM_KEYS
            },
        }
        for event in payload["events"]
    ]
    return kept


def event_log_of(order: Order) -> Ga4MpEventLog:
    """The order's log row: the one that exists, else a new ``PENDING`` one.
    The row is the order's idempotency record, one per order."""
    log, _ = Ga4MpEventLog.objects.get_or_create(order=order)
    return log
