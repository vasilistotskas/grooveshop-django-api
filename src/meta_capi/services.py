"""Build Meta Conversions API events from domain objects.

The functions here turn an ``Order`` / ``UserAccount`` / etc. into
``facebook_business.adobjects.serverside.event.Event`` instances and
hand them off to ``MetaCapiClient``. They are pure builders — they
don't do I/O on their own. Dispatch goes through ``tasks.py`` so a
slow Meta endpoint never blocks a request thread.

Why builders are decoupled from the Celery task:
* Tests don't have to mock the broker; they call the builder, assert
  on the resulting Event, and skip the dispatch leg entirely.
* If we ever add a synchronous "send a single test event" admin
  action, it can re-use the builder without copy-paste.
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any

from django.conf import settings
lazy from facebook_business.adobjects.serverside.action_source import (
    ActionSource,
)
lazy from facebook_business.adobjects.serverside.content import Content
lazy from facebook_business.adobjects.serverside.custom_data import CustomData
lazy from facebook_business.adobjects.serverside.event import Event
lazy from facebook_business.adobjects.serverside.user_data import UserData

from core.store_settings import store_setting
from core.utils.i18n import get_order_language
from core.utils.tenant_urls import get_tenant_base_url, get_tenant_frontend_url
from meta_capi.events import META_EVENT_ID_KEYS, ContentType, StandardEvent
from order.models.order import Order
from product.models.product import Product
from tenant.credentials import (
    tenant_meta_capi_access_token,
    tenant_meta_pixel_id,
)
from tenant.membership import bound_tenant
from user.models.account import UserAccount

logger = logging.getLogger(__name__)


def _action_source_website():
    """Return the ``ActionSource.WEBSITE`` enum value.

    Why an enum and not the string ``"website"``: ``facebook_business``
    25.0.1 tightened ``Event.action_source`` to require an
    ``ActionSource`` member; the previous string-based assignment
    raised ``TypeError on value: website`` at dispatch time, which
    silently torpedoed every CAPI event in production (verified
    2026-05-07 via a manual ``CompleteRegistration`` test event —
    audit row landed as ``status=failed``). For browser-originated
    events that are MINTED server-side (Stripe webhook, COD voucher
    mint) ``WEBSITE`` is still the right value — Meta uses
    ``SYSTEM_GENERATED`` only for fully autonomous events with no
    user interaction (e.g. a renewal we triggered ourselves).
    """
    return ActionSource.WEBSITE


def _decimal_to_float(value: Decimal | float | None) -> float | None:
    if value is None:
        return None
    return float(value)


def _meta_context(order: Order) -> dict[str, Any]:
    """Pull the meta context dict the storefront forwarded at order
    creation. Always returns a dict so callers don't have to None-guard.
    """
    metadata = order.metadata or {}
    raw = metadata.get("meta") or {}
    if not isinstance(raw, dict):
        return {}
    return raw


def _event_id_for(order: Order, key: str) -> str | None:
    """Pull a previously-minted event_id from the order metadata.

    Keys are constrained to ``META_EVENT_ID_KEYS`` to keep the
    surface small — we don't want any field of order.metadata to
    sneak into the dedup namespace.
    """
    if key not in META_EVENT_ID_KEYS:
        return None
    ctx = _meta_context(order)
    event_ids = ctx.get("event_ids") or {}
    if not isinstance(event_ids, dict):
        return None
    value = event_ids.get(key)
    return str(value) if value else None


def _consent_granted(order: Order) -> bool:
    """Return True iff the customer granted ad-storage consent at
    order creation. Defaults to False — without explicit consent we
    do not dispatch CAPI events.
    """
    ctx = _meta_context(order)
    consent = ctx.get("consent") or {}
    if not isinstance(consent, dict):
        return False
    return bool(consent.get("ads"))


def is_capi_enabled() -> bool:
    """Master kill switch: ``META_CAPI_ENABLED`` extra_settings row.

    Also requires both a Meta Pixel ID and a Meta CAPI access token to
    be configured on the active tenant (``Tenant.meta_pixel_id`` /
    ``Tenant.meta_capi_access_token`` — tenant-only, no platform/env
    fallback; see ``src/tenant/credentials.py``). Flipping the toggle alone
    without those would otherwise produce a flood of FAILED log rows from
    the Celery dispatcher (config errors are non-retryable). Treating
    missing config as "disabled" keeps the audit table clean and lets ops
    stage credentials before flipping the toggle.

    Re-evaluated on every dispatch — operators flipping the toggle
    in the Django admin take effect on the next event, modulo
    ``Setting.get``'s lookup cost (one indexed PK fetch per call,
    not per event-type).

    A suspended store sends nothing. The work its suspension still runs
    (``run_for_all_tenants(..., include_suspended=True)``) finishes what
    the store owes its customers, such as a refund still pending at the
    provider; reporting it to Meta is marketing, which is not owed. Every
    dispatch task reads this, so it is the one place the rule lives.
    """
    if not bool(store_setting("META_CAPI_ENABLED")):
        return False
    # Tenant-only credentials, no platform fallback — an unconfigured
    # tenant is simply "disabled", not an error.
    # `bool(...)`, not the bare `and`: `and` yields its last truthy
    # operand, so this function annotated `-> bool` was returning the CAPI
    # access token itself. Any caller comparing `is True` saw False, and
    # the secret travelled somewhere only a flag was expected.
    if not (tenant_meta_pixel_id() and tenant_meta_capi_access_token()):
        return False
    # Credentials are read off the bound store, so there is one here.
    tenant = bound_tenant()
    return tenant is not None and not tenant.is_suspended


def _build_user_data(order: Order) -> Any:
    """Build a UserData object for the order.

    The ``facebook_business`` SDK auto-normalises (lower/strip) and
    SHA-256 hashes em/ph/fn/ln/ct/st/zp/country before serialising,
    so we pass raw values. fbp/fbc/UA/IP pass through unhashed —
    correct per Meta spec; hashing them would break attribution.
    """
    ctx = _meta_context(order)

    country_code = None
    try:
        country_code = (order.country.alpha_2 or "").lower() or None
    except Exception:  # pragma: no cover — defensive
        country_code = None

    user_account: UserAccount | None = order.user
    external_id = (
        str(user_account.id)
        if user_account and user_account.is_authenticated
        else None
    )

    return UserData(
        email=(order.email or "").strip().lower() or None,
        # An invalid number is stored as its raw input, with no country
        # code: its hash could never match, and the SDK refuses to
        # normalise it at send time, which would lose the whole event.
        # A valid one renders as E.164, without any extension.
        phone=(
            str(order.phone) if order.phone and order.phone.is_valid() else None
        ),
        first_name=(order.first_name or "").strip().lower() or None,
        last_name=(order.last_name or "").strip().lower() or None,
        city=(order.city or "").strip().lower() or None,
        zip_code=(order.zipcode or "").strip().lower() or None,
        country_code=country_code,
        external_id=external_id,
        # fbp / fbc / UA / IP MUST NOT be hashed.
        client_ip_address=ctx.get("client_ip_address") or None,
        client_user_agent=ctx.get("client_user_agent") or None,
        fbp=ctx.get("fbp") or None,
        fbc=ctx.get("fbc") or None,
    )


def _content_for_order_item(item: Any) -> Any:
    return Content(
        product_id=str(item.product_id) if item.product_id else None,
        quantity=int(item.quantity or 0),
        item_price=_decimal_to_float(
            getattr(getattr(item, "price", None), "amount", None)
        ),
    )


def _build_purchase_custom_data(order: Order) -> Any:
    items = list(order.items.all())
    contents = [_content_for_order_item(item) for item in items]
    content_ids = [str(item.product_id) for item in items if item.product_id]
    due = order.amount_due
    value = (
        _decimal_to_float(due.amount)
        if due is not None and getattr(due, "amount", None) is not None
        else 0.0
    )
    currency = (
        due.currency.code.upper()
        if due is not None and getattr(due, "currency", None)
        else settings.DEFAULT_CURRENCY
    )

    return CustomData(
        currency=currency,
        value=value,
        content_type=str(ContentType.PRODUCT),
        content_ids=content_ids,
        contents=contents,
        num_items=sum(int(item.quantity or 0) for item in items),
        order_id=str(order.id),
    )


def _build_initiate_checkout_custom_data(order: Order) -> Any:
    items = list(order.items.all())
    contents = [_content_for_order_item(item) for item in items]
    content_ids = [str(item.product_id) for item in items if item.product_id]

    # Compute the *expected* checkout total (items + shipping + payment
    # method fee, minus promotion/loyalty discounts). Using
    # ``amount_due`` here would report 0 for COD orders (which only
    # flip to paid on reconciliation), tanking InitiateCheckout value
    # reporting and breaking funnel ROAS for COD-heavy markets like
    # Greece. Discounts must be subtracted or InitiateCheckout
    # over-reports against the Purchase event (which reads the
    # post-discount ``amount_due``) and Meta flags the funnel as a
    # conversion-value discrepancy. Gift cards are intentionally NOT
    # subtracted — they are payment, and Purchase's ``amount_due``
    # excludes them the same way only for the provider-charged part,
    # so the expected value stays the customer's economic commitment.
    total_items = order.total_price_items
    shipping = order.shipping_price
    fee = order.payment_method_fee

    def _money_amount(money: Any) -> Any:
        if money is None:
            return 0
        amt = getattr(money, "amount", None)
        return amt if amt is not None else 0

    expected_total = (
        _money_amount(total_items)
        + _money_amount(shipping)
        + _money_amount(fee)
        - _money_amount(order.discount_amount)
        - _money_amount(order.loyalty_discount)
    )
    value = _decimal_to_float(max(expected_total, 0)) or 0.0

    # Currency lookup walks total_items → amount_due → settings default
    # so we always emit a real ISO code even if the order has no items.
    currency = settings.DEFAULT_CURRENCY
    for source in (total_items, order.amount_due):
        cur = getattr(source, "currency", None) if source is not None else None
        if cur is not None:
            currency = cur.code.upper()
            break

    return CustomData(
        currency=currency,
        value=value,
        content_type=str(ContentType.PRODUCT),
        content_ids=content_ids,
        contents=contents,
        num_items=sum(int(item.quantity or 0) for item in items),
    )


def _build_refund_custom_data(order: Order, amount: Decimal | None) -> Any:
    due = order.amount_due
    fallback = (
        _decimal_to_float(due.amount)
        if due is not None and getattr(due, "amount", None) is not None
        else 0.0
    )
    value = _decimal_to_float(amount) if amount is not None else fallback
    currency = (
        due.currency.code.upper()
        if due is not None and getattr(due, "currency", None)
        else settings.DEFAULT_CURRENCY
    )
    return CustomData(
        currency=currency,
        value=value,
        order_id=str(order.id),
    )


def _success_url_for_order(order: Order) -> str:
    """Build the storefront success URL — Meta uses ``event_source_url``
    as a hint for content-matching and reporting, so we send the
    canonical user-facing URL even though the event was minted
    server-side. Never the order's uuid: it opens a guest order, so the
    page's address does not hold it.

    Uses the active tenant's storefront domain (via
    ``get_tenant_frontend_url``) rather than the platform-wide
    ``settings.NUXT_BASE_URL``, so a tenant-B order reports back to
    tenant-B's domain instead of webside.gr. In the order's language,
    which is the locale the checkout ran in — the page the shopper was
    actually on.
    """
    base = get_tenant_base_url()
    if not base:
        return ""
    return get_tenant_frontend_url(
        "/checkout/success", language=get_order_language(order)
    )


def _new_event(
    *,
    name: StandardEvent | str,
    event_id: str,
    user_data: Any,
    custom_data: Any | None,
    event_source_url: str,
    event_time: int,
) -> Event:
    return Event(
        event_name=str(name),
        event_time=event_time,
        event_id=event_id,
        event_source_url=event_source_url or None,
        action_source=_action_source_website(),
        user_data=user_data,
        custom_data=custom_data,
    )


def build_purchase_event(order: Order) -> tuple[Event, str]:
    """Build a Purchase event for ``order``.

    Returns the SDK Event and the ``event_id`` used. The same id is
    pushed to the browser via the order detail response so the
    success page can fire the matching pixel call with
    ``{eventID}`` for dedup.
    """
    # Fall back to a DETERMINISTIC per-order id (not a random uuid) so two
    # server dispatches of the same order's Purchase — e.g. a COD order with
    # no browser-minted id, or a retry — collide on Meta's dedup instead of
    # being counted twice (G0198). A browser-minted id still wins when
    # present, preserving server↔pixel dedup. The order's number, never its
    # uuid: a guest's uuid opens the order, and this id goes to Meta.
    event_id = _event_id_for(order, "purchase") or f"purchase-{order.pk}"
    event = _new_event(
        name=StandardEvent.PURCHASE,
        event_id=event_id,
        event_time=int(time.time()),
        user_data=_build_user_data(order),
        custom_data=_build_purchase_custom_data(order),
        event_source_url=_success_url_for_order(order),
    )
    return event, event_id


def build_initiate_checkout_event(order: Order) -> tuple[Event, str]:
    # An order starts one checkout: with no browser-minted id, the order's
    # number keeps every copy of the dispatch one event (see Purchase).
    event_id = (
        _event_id_for(order, "initiate_checkout")
        or f"initiate-checkout-{order.pk}"
    )
    event = _new_event(
        name=StandardEvent.INITIATE_CHECKOUT,
        event_id=event_id,
        event_time=int(time.time()),
        user_data=_build_user_data(order),
        custom_data=_build_initiate_checkout_custom_data(order),
        event_source_url=_success_url_for_order(order),
    )
    return event, event_id


def build_refund_event(
    order: Order, amount: Decimal | None, *, refund_id: int
) -> tuple[Event, str]:
    """Build the Refund event of one refund of ``order``: the ledger's
    REFUND row ``refund_id``.

    The row is the refund, so its number is the event's id: every copy of
    the task that sends it (a retry, a message delivered again, the sweep's
    copy of a publish) sends the same event, and a second refund of the
    order is another. A browser never sends a Refund, so nothing else has
    to match it.
    """
    event_id = f"refund-{refund_id}"
    # "Refund" isn't a Meta standard event — passed as a custom
    # string so call sites still see it as a known constant.
    event = _new_event(
        name="Refund",
        event_id=event_id,
        event_time=int(time.time()),
        user_data=_build_user_data(order),
        custom_data=_build_refund_custom_data(order, amount),
        event_source_url=_success_url_for_order(order),
    )
    return event, event_id


def build_browse_event(
    name: StandardEvent,
    product: Product,
    *,
    quantity: int,
    language: str,
    event_id: str,
    event_time: int,
    fbp: str | None,
    fbc: str | None,
    client_ip_address: str | None,
    client_user_agent: str | None,
) -> Event:
    """A ViewContent or AddToCart of *quantity* units of *product*.

    The price is the one the product page shows (the storefront's
    ``productCurrentPrice``: the effective price, else the final price) and
    never the caller's. No account fields: the browser leg sends none.
    """
    unit_price = (
        product.effective_price
        if product.effective_price is not None
        else product.final_price.amount
    )
    content_id = str(product.id)
    return _new_event(
        name=name,
        event_id=event_id,
        event_time=event_time,
        event_source_url=get_tenant_frontend_url(
            product.storefront_path, language=language
        ),
        user_data=UserData(
            client_ip_address=client_ip_address,
            client_user_agent=client_user_agent,
            fbp=fbp,
            fbc=fbc,
        ),
        custom_data=CustomData(
            currency=settings.DEFAULT_CURRENCY,
            value=_decimal_to_float(unit_price * quantity),
            content_type=str(ContentType.PRODUCT),
            content_ids=[content_id],
            content_name=product.safe_translation_getter(
                "name", language_code=language, any_language=True
            ),
            contents=[
                Content(
                    product_id=content_id,
                    quantity=quantity,
                    item_price=_decimal_to_float(unit_price),
                )
            ],
        ),
    )


def should_dispatch_for_order(order: Order) -> bool:
    """Combine the master toggle and the per-order consent check.

    The master toggle is ops-controlled (kill switch); the consent
    check protects individual customers. Both must be True.
    """
    if not is_capi_enabled():
        return False
    return _consent_granted(order)


def build_complete_registration_event(
    user: UserAccount,
    *,
    fbp: str | None = None,
    fbc: str | None = None,
    client_ip_address: str | None = None,
    client_user_agent: str | None = None,
    event_source_url: str | None = None,
    event_id: str | None = None,
) -> tuple[Event, str]:
    """Build CompleteRegistration for an account that just signed up.

    Unlike order events we don't have a persisted meta context to
    pull from — the allauth signal handler is responsible for
    reading the storefront's consent and Meta headers and passing
    them in.
    """
    user_data = UserData(
        email=(user.email or "").strip().lower() or None,
        external_id=str(user.id),
        client_ip_address=client_ip_address or None,
        client_user_agent=client_user_agent or None,
        fbp=fbp or None,
        fbc=fbc or None,
    )
    # When the storefront forwarded the browser's event id, reuse it so Meta
    # deduplicates the browser pixel and server CAPI pair. Otherwise fall back
    # to the account's number so every copy of the task sends the same event.
    eid = event_id or f"complete-registration-{user.pk}"
    event = _new_event(
        name=StandardEvent.COMPLETE_REGISTRATION,
        event_id=eid,
        event_time=int(time.time()),
        user_data=user_data,
        custom_data=None,
        event_source_url=event_source_url or "",
    )
    return event, eid
