"""The Viva Wallet webhook endpoint: the URL view, the registration handshake,
the rate limit and the event dispatcher.
"""

import hashlib
import json
import logging

from django import db
from django.core import cache as django_cache
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from core.cache_backend import REDIS_UNAVAILABLE
from core.client_ip import client_ip_or_peer
from giftcard.models import GiftCardPurchase
from order.models.order import Order
from order.payments import viva_settlement
from order.webhooks.viva.disputes import (
    VIVA_ACCOUNT_TRANSACTION_CREATED,
    _handle_account_transaction_event,
)
from order.webhooks.viva.gift_cards import _process_gift_card_purchase_event
from order.webhooks.viva.payments import (
    VIVA_TRANSACTION_PRICE_CALCULATED,
    _handle_payment_failed,
    _handle_transaction_price_calculated,
)
from order.webhooks.viva.reversals import _handle_reversal_created
from order.webhooks.viva.tenants import (
    _order_exists_on_unavailable_tenant,
    _process_in_first_verifying_tenant,
    _resolve_tenant_candidates,
    viva_order_code_q,
)
from order.webhooks.viva.verification import (
    _fetch_verification_key,
    _read_event_transaction,
    _read_reversal,
)
from tenant import credentials as tenant_credentials

logger = logging.getLogger(__name__)


@csrf_exempt
@require_http_methods(["GET", "POST"])
def viva_wallet_webhook(request):
    if request.method == "GET":
        return _handle_verification(request)
    return _handle_webhook_event(request)


def _webhook_get_rate_limit(request, *, answer_is_free: bool) -> bool:
    """Return True when the request should be blocked.

    Applies a 10-req/hour per-IP cap on the GET verification endpoint.

    With Redis unreachable it fails OPEN only while ``answer_is_free``:
    the store has its verification key stored, so answering costs one
    credentials read and nothing else, and a Redis outage must not take
    down Viva's handshake. Without a stored key every answer fetches it
    from Viva with the store's credentials, so an unthrottled caller would
    spend the store's Viva budget: the cache's error goes on, and the
    request is refused with 503 (``core.middleware.strict_cache``, the rule
    beside ``core.cache_backend.STRICT_KEY_PREFIXES``). Only the cache's
    unavailability is caught; any other error is a bug.

    Keyed on ``client_ip_or_peer``, never a bare ``X-Real-IP``: a caller
    that chooses that header gets a fresh budget per request.

    Deliberately NOT an IP allowlist, though Viva publishes its ranges
    (VIVA_WEBHOOK_IPS_PRODUCTION / _DEMO): that would fail CLOSED on the
    handshake, and a range changing on Viva's side would silently break
    webhook registration for every tenant. The rate limit degrades
    instead. Tighten this only together with a way to notice that
    breakage.
    """
    ip = client_ip_or_peer(request)
    key = "viva_wh_get:" + hashlib.sha256(ip.encode()).hexdigest()[:24]
    try:
        return django_cache.cache.count_in_window(key, 3600) > 10
    except REDIS_UNAVAILABLE:
        if not answer_is_free:
            raise
        logger.warning("viva_webhook GET rate-limit: cache error, failing open")
        return False


def _handle_verification(request):

    creds = tenant_credentials.viva_wallet_credentials()
    verification_key = creds["webhook_verification_key"]

    if _webhook_get_rate_limit(request, answer_is_free=bool(verification_key)):
        logger.warning(
            "Viva webhook GET rate limit hit | remote_addr=%s",
            request.META.get("REMOTE_ADDR", ""),
        )
        return JsonResponse({"error": "Too many requests"}, status=429)

    logger.info(
        "Viva webhook GET verification request | "
        "remote_addr=%s | x-forwarded-for=%s",
        request.META.get("REMOTE_ADDR", ""),
        request.META.get("HTTP_X_FORWARDED_FOR", ""),
    )

    if verification_key:
        logger.info("Using configured Viva Wallet webhook verification key")
    else:
        logger.info(
            "Viva Wallet webhook verification key not set — fetching from Viva"
        )
        verification_key = _fetch_verification_key(creds)

    if not verification_key:
        logger.error(
            "Viva Wallet webhook verification key unavailable — "
            "GET verification will fail"
        )
        return JsonResponse({"error": "Not configured"}, status=500)

    logger.info("Returning Viva verification key")
    return JsonResponse(
        {"Key": verification_key},
        json_dumps_params={"separators": (",", ":")},
    )


def _handle_webhook_event(request):

    # === DEBUG: log all request details ===
    logger.info(
        "Viva webhook POST received | "
        "remote_addr=%s | x-forwarded-for=%s | x-real-ip=%s | "
        "content_type=%s | content_length=%s | host=%s",
        request.META.get("REMOTE_ADDR", ""),
        request.META.get("HTTP_X_FORWARDED_FOR", ""),
        request.META.get("HTTP_X_REAL_IP", ""),
        request.META.get("CONTENT_TYPE", ""),
        request.META.get("CONTENT_LENGTH", ""),
        request.META.get("HTTP_HOST", ""),
    )

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError) as exc:
        logger.error(
            "Invalid JSON in Viva Wallet webhook | error=%s | body_len=%d | "
            "body_preview=%s",
            exc,
            len(request.body),
            request.body[:500].decode("utf-8", errors="replace"),
        )
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    event_data = body.get("EventData", {})
    event_type_id = body.get("EventTypeId")

    transaction_id = event_data.get("TransactionId", "")
    order_code = event_data.get("OrderCode")
    status_id = event_data.get("StatusId", "")

    # Allowlisted log to avoid persisting PII (customer name, email,
    # transaction details, amounts) into structured log aggregation —
    # GDPR Art. 32. The transaction is named by its hash here
    # (``transaction_hash`` says why that is a name, not a secret).
    txn_hash = viva_settlement.transaction_hash(transaction_id)
    logger.info(
        "Viva webhook payload | event_type=%s | order_code=%s | "
        "status_id=%s | txn_hash=%s",
        event_type_id,
        order_code,
        status_id,
        txn_hash,
    )

    logger.info(
        "Viva Wallet webhook parsed",
        extra={
            "event_type_id": event_type_id,
            "transaction_id": transaction_id,
            "order_code": order_code,
            "status_id": status_id,
        },
    )

    if event_type_id == VIVA_ACCOUNT_TRANSACTION_CREATED:
        return _handle_account_transaction_event(request, event_data)

    if not order_code:
        logger.warning("No OrderCode in Viva Wallet webhook")
        return JsonResponse({"status": "ok"})

    # Resolve the owning tenant. Every ORM call below must run inside
    # that tenant's schema_context — otherwise we'd query the public
    # schema (where Order rows do not live) and silently drop the
    # webhook on the floor.
    candidates = _resolve_tenant_candidates(order_code)
    if not candidates:
        if _order_exists_on_unavailable_tenant(order_code):
            # Refuse to acknowledge so Viva redelivers once the operator
            # reactivates the tenant. Acknowledging would drop a PAID
            # order on the floor — see the helper's docstring.
            logger.error(
                "Viva webhook for order code %s belongs to a suspended or "
                "inactive tenant — refusing to acknowledge so Viva "
                "redelivers. Reactivate the tenant within 24h or the "
                "order is auto-cancelled WITHOUT refund.",
                order_code,
            )
            return JsonResponse(
                {"status": "tenant_unavailable"},
                status=503,
            )
        logger.error(
            "Order not found for Viva Wallet order code: %s | "
            "(no tenant matched metadata.viva_order_codes + "
            "viva_order_codes[])",
            order_code,
        )
        return JsonResponse({"status": "ok"})

    # Verification-driven selection across an order-code collision.
    #
    # The order code is merchant-editable metadata, so a single match is
    # not proof of ownership. Process in the tenant whose Viva
    # credentials actually VERIFY the transaction: a candidate that does
    # not own it fails the Retrieve-Transaction call, and
    # ``_process_event_in_tenant`` returns 500 with its atomic block
    # rolled back (no side effects), so we move to the next candidate.
    # The true owner verifies and returns 200. If EVERY candidate
    # returns 500 — all wrong, or the real owner's verification is
    # transiently unavailable — we return that 500 so Viva redelivers,
    # exactly as the single-tenant path always has.
    #
    # Each candidate is entered via ``tenant_context(tenant)`` (not
    # ``schema_context(schema_name)``) so ``connection.tenant`` is the
    # REAL row: ``viva_wallet_credentials()`` (tenant-only, no settings
    # fallback) needs the real fields, including inside
    # ``VivaWalletPaymentProvider.__init__`` which authenticates this
    # very webhook.
    return _process_in_first_verifying_tenant(
        candidates,
        request,
        subject=f"order code {order_code}",
        process=lambda: _process_event_in_tenant(
            order_code=order_code,
            event_type_id=event_type_id,
            event_data=event_data,
            transaction_id=transaction_id,
            status_id=status_id,
            txn_hash=txn_hash,
        ),
    )


def _process_event_in_tenant(
    *,
    order_code: str,
    event_type_id,
    event_data: dict,
    transaction_id: str,
    status_id: str,
    txn_hash: str,
) -> JsonResponse:
    """Run the Viva webhook state-machine inside an active tenant schema.

    Caller must already be inside ``tenant_context(tenant)``.
    """
    # Gift-card purchases are NOT orders — their Viva orderCode lives on
    # ``GiftCardPurchase.payment_id``. Resolve them first: the same
    # verify-then-select contract applies (an unverifiable transaction
    # raises so the outer loop tries the next tenant candidate).

    purchase = GiftCardPurchase.objects.filter(
        payment_id=str(order_code), provider_code="viva_wallet"
    ).first()
    if purchase is not None:
        return _process_gift_card_purchase_event(
            purchase=purchase,
            event_type_id=event_type_id,
            event_data=event_data,
            transaction_id=transaction_id,
            txn_hash=txn_hash,
            order_code=order_code,
        )

    order = Order.objects.filter(viva_order_code_q(order_code)).first()

    if not order:
        logger.error(
            "Viva webhook: tenant schema=%s resolved but Order vanished "
            "(order_code=%s, searched metadata.viva_order_codes + "
            "viva_order_codes[])",
            db.connection.schema_name,
            order_code,
        )
        return JsonResponse({"status": "ok"})

    logger.info(
        "Viva webhook matched order #%s (uuid=%s, status=%s, "
        "payment_status=%s) in tenant=%s",
        order.id,
        order.uuid,
        order.status,
        order.payment_status,
        db.connection.schema_name,
    )

    # Idempotency: the ``VivaWebhookEvent`` row of ``(transaction_id,
    # event_type_id)`` is the single source of truth, the same one a
    # payment read back from Viva writes (``viva_settlement``). The
    # unique constraint blocks replays at the DB level — admin metadata
    # edits cannot reopen the door.
    handle, read = _EVENT_HANDLERS.get(event_type_id, (None, None))
    try:
        viva_settlement.apply_event(
            order,
            event_type_id=event_type_id,
            event_data=event_data,
            transaction_id=transaction_id,
            order_code=str(order_code or ""),
            status_id=str(status_id or ""),
            handle=handle,
            read=read,
        )
    except RuntimeError as exc:
        # Raised by a handler when Viva's verification API is
        # unreachable. Returning 500 signals Viva to retry the webhook;
        # the VivaWebhookEvent row is NOT persisted (transaction rolled
        # back) so the retry will be processed fresh.
        logger.error("Viva webhook processing error: %s", exc)
        return JsonResponse(
            {"error": "Internal verification error, please retry"},
            status=500,
        )

    return JsonResponse({"status": "ok"})


#: The handler of each Viva ``EventTypeId`` an order receives, per Viva's
#: documentation (Transaction Payment Created, Reversal Created, Failed and
#: Price Calculated, the commission), with what it reads from Viva before
#: the order row is locked.
_EVENT_HANDLERS: dict[
    int, tuple[viva_settlement.EventHandler, viva_settlement.EventRead]
] = {
    viva_settlement.VIVA_TRANSACTION_PAYMENT_CREATED: (
        viva_settlement.handle_payment_created,
        viva_settlement.read_payment_created,
    ),
    1797: (_handle_reversal_created, _read_reversal),
    1798: (_handle_payment_failed, _read_event_transaction),
    VIVA_TRANSACTION_PRICE_CALCULATED: (
        _handle_transaction_price_calculated,
        _read_event_transaction,
    ),
}
