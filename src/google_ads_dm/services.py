"""When a paid order's purchase goes to Google Ads, and what it holds.

Pure gates and builders: no I/O of their own. The send is ``tasks.py``, so a
slow Google endpoint never blocks a request thread. What is sent and why is
``docs/google-ads-data-manager.md``.

Every field name and value below is the Data Manager API's, from
https://developers.google.com/data-manager/api/devguides/events/google-ads/online/send-events
(the request, the destination, the identifier rules) and
https://developers.google.com/data-manager/api/devguides/concepts/formatting
(how an email and a phone number are normalised before hashing).
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Any

from django.conf import settings

from core import store_settings
from order.checkout.google_ads_context import CLICK_ID_KEYS, GoogleAdsContext
from order.models.order import Order
from tenant.credentials import (
    tenant_google_ads_customer_id,
    tenant_google_ads_login_customer_id,
    tenant_google_ads_purchase_conversion_action_id,
)
from tenant.membership import bound_tenant

ENABLED_SETTING = "GOOGLE_ADS_SERVER_PURCHASES_ENABLED"

#: ``accountType`` of a Google Ads account (``Destination.operatingAccount``
#: and ``loginAccount``).
ACCOUNT_TYPE = "GOOGLE_ADS"
#: ``Event.eventSource``: "If set, must be ``WEB`` or ``APP``". The order is
#: placed on the website.
EVENT_SOURCE = "WEB"
#: ``Encoding`` of the hashed identifiers: SHA-256, hexadecimal.
ENCODING_HEX = "HEX"
#: ``ConsentStatus`` values.
CONSENT_GRANTED = "CONSENT_GRANTED"
CONSENT_DENIED = "CONSENT_DENIED"

#: The domains whose addresses ignore dots and a ``+tag`` in the local part:
#: Google's formatting page has the rule for "gmail.com or googlemail.com"
#: alone and says other domains keep them.
_GMAIL_DOMAINS = frozenset({"gmail.com", "googlemail.com"})
_WHITESPACE = re.compile(r"\s+")

#: What the logged payload leaves out: the click id and the hashed email and
#: phone are personal data (``Order.PERSONAL_METADATA``, ``order.email``).
_PERSONAL_EVENT_KEYS = ("adIdentifiers", "userData")


def is_google_ads_dm_enabled() -> bool:
    """The store sends its paid orders to Google Ads: the switch is on, the
    platform has its credential configuration, and the store has its customer ID
    and its purchase conversion action ID.

    The store's ids are tenant-only with no platform fallback: an
    unconfigured store is "disabled", not an error, and flipping the switch
    alone writes nothing. Read on every send. A suspended store sends
    nothing: reporting a sale is advertising, which a suspended store is not
    owed (``tenant.celery.run_for_all_tenants``).
    """
    if not store_settings.store_setting(ENABLED_SETTING):
        return False
    if not settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE:
        return False
    if not (
        tenant_google_ads_customer_id()
        and tenant_google_ads_purchase_conversion_action_id()
    ):
        return False
    tenant = bound_tenant()
    return tenant is not None and not tenant.is_suspended


def google_ads_context(order: Order) -> GoogleAdsContext | None:
    """The shopper's click id and ad consent the checkout stored, or
    ``None`` for an order placed without advertising consent
    (``order.checkout.google_ads_context``)."""
    return (order.metadata or {}).get("google_ads") or None


def normalise_email(email: str) -> str:
    """*email* as Google's formatting page asks before hashing: no
    whitespace, lowercase, and for ``gmail.com`` / ``googlemail.com`` no dots
    and no ``+tag`` in the local part."""
    value = _WHITESPACE.sub("", email).lower()
    local, _, domain = value.rpartition("@")
    if domain in _GMAIL_DOMAINS:
        local = local.split("+", 1)[0].replace(".", "")
    return f"{local}@{domain}"


def hash_identifier(value: str) -> str:
    """SHA-256 of *value*, in hexadecimal (``encoding: HEX``)."""
    return hashlib.sha256(value.encode()).hexdigest()


def _user_identifiers(order: Order) -> list[dict[str, str]]:
    identifiers: list[dict[str, str]] = []
    if order.email:
        identifiers.append(
            {"emailAddress": hash_identifier(normalise_email(order.email))}
        )
    if order.phone:
        # ``PhoneNumberField``: already E.164 (``+`` and digits).
        identifiers.append(
            {"phoneNumber": hash_identifier(order.phone.as_e164)}
        )
    return identifiers


def click_identifier(context: GoogleAdsContext) -> dict[str, Any]:
    """The one ``adIdentifiers`` entry of the click: the first of ``gclid``,
    ``gbraid``, ``wbraid`` the context holds, else none."""
    values = dict(context)
    for key in CLICK_ID_KEYS:
        if key in values:
            return {key: values[key]}
    return {}


def has_identifier(order: Order, context: GoogleAdsContext) -> bool:
    """At least one identifier would go with the event: the click id, or a
    hashed email or phone the shopper allowed (``ad_user_data``). Google
    refuses an event with none."""
    return bool(
        click_identifier(context)
        or (context["ad_user_data"] and _user_identifiers(order))
    )


def build_purchase_body(
    order: Order, context: GoogleAdsContext, *, purchased_at_micros: int
) -> dict[str, Any]:
    """The request body of the order's purchase.

    ``transactionId`` is the order's id, which the storefront's Google Ads
    tag reports on the success page as ``transaction_id``
    (``useCheckoutSuccess``), so Google deduplicates the two in the store's
    purchase conversion action; ``conversionValue`` and ``currency`` are the
    tag's too (``amountDue`` and the order's currency). The click id goes as
    sent, and the hashed email and phone only when the shopper granted
    ``ad_user_data``. ``eventTimestamp`` is the moment of the purchase
    (``google_ads_dm.tasks.schedule_purchase``).
    """
    destination: dict[str, Any] = {
        "operatingAccount": {
            "accountType": ACCOUNT_TYPE,
            "accountId": tenant_google_ads_customer_id(),
        },
        "productDestinationId": tenant_google_ads_purchase_conversion_action_id(),
    }
    if login_id := tenant_google_ads_login_customer_id():
        destination["loginAccount"] = {
            "accountType": ACCOUNT_TYPE,
            "accountId": login_id,
        }

    def consent(granted: bool) -> str:
        return CONSENT_GRANTED if granted else CONSENT_DENIED

    event: dict[str, Any] = {
        "eventTimestamp": datetime.fromtimestamp(
            purchased_at_micros / 1_000_000, tz=UTC
        ).isoformat(),
        "transactionId": str(order.pk),
        "conversionValue": float(order.amount_due.amount),
        "currency": order.amount_due.currency.code.upper(),
        "eventSource": EVENT_SOURCE,
    }
    if click := click_identifier(context):
        event["adIdentifiers"] = click
    if context["ad_user_data"] and (identifiers := _user_identifiers(order)):
        event["userData"] = {"userIdentifiers": identifiers}

    return {
        "destinations": [destination],
        "consent": {
            "adUserData": consent(context["ad_user_data"]),
            "adPersonalization": consent(context["ad_personalization"]),
        },
        "encoding": ENCODING_HEX,
        "events": [event],
    }


def loggable_body(body: dict[str, Any]) -> dict[str, Any]:
    """*body* as ``GoogleAdsDmEventLog.payload`` keeps it: without the
    shopper's click id and hashed email and phone."""
    return {
        **body,
        "events": [
            {
                key: value
                for key, value in event.items()
                if key not in _PERSONAL_EVENT_KEYS
            }
            for event in body["events"]
        ],
    }
