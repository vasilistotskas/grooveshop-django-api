"""Which tenant a Viva event belongs to: candidates by order code or sale id,
and the first tenant whose Viva account verifies it.
"""

import logging

from django.db.models import Q
from django_tenants import utils as tenant_utils

from giftcard.models import GiftCardPurchase
from order.enum.payment_transaction import (
    PaymentTransactionKind,
)
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.viva_provider import (
    VivaWalletPaymentProvider,
)
from order.webhooks.viva.verification import _check_source_ip
from tenant.models import Tenant

logger = logging.getLogger(__name__)


def _resolve_tenant_candidates(order_code: str) -> list:
    """Every active, non-suspended tenant whose Order matches order_code.

    Viva webhooks land in the public schema (no tenant routing exists at
    the HTTP layer for machine-to-machine callers), so ownership is
    found by iterating tenants and looking the order up via
    ``viva_order_code_q`` — matching any code in the
    ``viva_order_codes`` history array, because every
    ``create_checkout_session`` mints a fresh code and a shopper on a
    stale tab may pay an earlier one.

    Returns ALL matches, not the first, because the order code lives in
    merchant-editable ``Order.metadata`` and is therefore NOT proof of
    ownership: a merchant could plant a rival's order code in one of
    their own orders. When more than one tenant matches, the caller
    disambiguates by Viva-credential verification — only the tenant
    whose Viva account actually holds the transaction can retrieve it —
    and processes in the first candidate that verifies (see
    ``_handle_webhook_event``). Suspended/inactive tenants are excluded:
    a re-delivery for a frozen tenant must not mutate its data; that
    case is handled separately by ``_order_exists_on_unavailable_tenant``.

    Real ``Tenant`` instances (not schema names) so callers enter them
    via ``tenant_context(tenant)`` — ``schema_context(schema_name)``
    only sets a bare ``FakeTenant`` on ``connection.tenant``, which
    breaks every ``viva_wallet_credentials()`` read (tenant-only, no
    settings fallback), including the Retrieve-Transaction call that
    authenticates the webhook.
    """
    if not order_code:
        return []

    candidates = []
    for tenant in Tenant.objects.active():
        with tenant_utils.schema_context(tenant.schema_name):
            if (
                Order.objects.filter(viva_order_code_q(order_code)).exists()
                or GiftCardPurchase.objects.filter(
                    payment_id=str(order_code),
                    provider_code="viva_wallet",
                ).exists()
            ):
                candidates.append(tenant)
    return candidates


def _order_exists_on_unavailable_tenant(order_code: object) -> bool:
    """True when the order lives on a suspended/inactive tenant.

    Separates "come back later" from "this code means nothing here".
    The caller must NOT acknowledge the first case: Viva only redelivers
    on a non-2xx, so a 200 drops the event permanently — the shopper has
    paid, the order stays PENDING, and 24h later
    ``auto_cancel_stuck_pending_orders`` cancels it with
    ``refund_payment=False``, restores stock and emails the customer
    that their order was cancelled. The money sits in the merchant's
    Viva account with no order and no alert. Unlike BoxNow there is no
    polling job to rescue it.
    """
    if not order_code:
        return False

    for tenant in Tenant.objects.unavailable():
        try:
            with tenant_utils.schema_context(tenant.schema_name):
                if (
                    Order.objects.filter(viva_order_code_q(order_code)).exists()
                    or GiftCardPurchase.objects.filter(
                        payment_id=str(order_code),
                        provider_code="viva_wallet",
                    ).exists()
                ):
                    return True
        except Exception:
            # A destroyed tenant's schema may be gone already; that is not
            # a "retry later" case, so the loop moves on. It does not move
            # on QUIETLY though: this loop is how an unauthenticated
            # webhook finds its tenant, and a tenant skipped because of an
            # unexpected error is otherwise indistinguishable from one
            # that simply did not hold the order code.
            logger.warning(
                "Viva webhook: skipped tenant %s while resolving order "
                "code %s — its schema may already be gone",
                getattr(tenant, "schema_name", tenant),
                order_code,
                exc_info=True,
            )
            continue
    return False


def viva_order_code_q(order_code: object) -> Q:
    """Match an Order by ANY Viva orderCode ever issued for it.

    Each ``create_checkout_session`` mints a fresh Viva orderCode and
    appends it to ``metadata['viva_order_codes']``. A shopper can
    complete payment on an earlier session (stale tab, back button,
    retry) whose orderCode is not the latest, so both the webhook and
    the browser-return lookup MUST resolve any issued code. Matching
    only the latest silently stranded the payment: Viva treats our 200
    as handled and never retries (see
    developer.viva.com/webhooks-for-payments/transaction-payment-created).

    ``metadata__contains`` is the field-level JSONB ``@>`` containment
    lookup (well-supported on PostgreSQL) rather than a key-transform
    ``__contains``.
    """
    return Q(metadata__contains={"viva_order_codes": [str(order_code)]})


def _tenants_holding_sale(tenants, sale_id: str) -> list:
    """The *tenants* whose ledger holds a Viva CHARGE for *sale_id*, or
    whose order was paid by that transaction."""

    holders = []
    for tenant in tenants:
        try:
            with tenant_utils.schema_context(tenant.schema_name):
                if (
                    PaymentTransaction.objects.filter(
                        kind=PaymentTransactionKind.CHARGE,
                        provider=VivaWalletPaymentProvider.code,
                        provider_reference__iexact=sale_id,
                    ).exists()
                    or Order.objects.filter(payment_id__iexact=sale_id).exists()
                    or GiftCardPurchase.objects.filter(
                        provider_code=VivaWalletPaymentProvider.code,
                        provider_transaction_id__iexact=sale_id,
                    ).exists()
                ):
                    holders.append(tenant)
        except Exception:
            # A destroyed tenant's schema may be gone already (see
            # ``_order_exists_on_unavailable_tenant``).
            logger.warning(
                "Viva webhook: skipped tenant %s while resolving a sale — "
                "its schema may already be gone",
                getattr(tenant, "schema_name", tenant),
                exc_info=True,
            )
    return holders


def _sale_exists_on_unavailable_tenant(sale_id: str) -> bool:
    """True when the sale is a payment of a suspended or inactive tenant:
    "come back later", not "this means nothing here"."""

    return bool(_tenants_holding_sale(Tenant.objects.unavailable(), sale_id))


def _resolve_tenant_candidates_for_sale(sale_id: str) -> list:
    """Every active tenant whose ledger holds a Viva CHARGE for *sale_id*, or
    whose order was paid by that transaction.

    An account transaction has no order code to resolve a tenant by, and
    trying every Viva-configured tenant's credentials against every wallet
    movement (fees, payouts, clearances) would cost one Viva API call per
    tenant per event. The sale id is what a dispute is about, and ours is on
    the ledger, so this is database lookups only; the Retrieve Transaction
    call that follows is still what authenticates the event.
    """

    return _tenants_holding_sale(Tenant.objects.active(), sale_id)


def _process_in_first_verifying_tenant(
    candidates, request, *, subject, process
):
    """Run *process* inside each candidate tenant until one does not answer
    500, and return that response (the last 500 when none does).

    The verify-then-select contract of the order-code resolution above, shared
    with the dispute path: a candidate that does not own the transaction fails
    its Retrieve Transaction call, so ``process`` answers 500 with its atomic
    block rolled back (no side effects) and the next candidate is tried.
    *subject* names what matched, for the log lines.
    """
    multi = len(candidates) > 1
    last_response = None
    for tenant in candidates:
        with tenant_utils.tenant_context(tenant):
            # Best-effort IP check — informational only; authentication
            # is the Retrieve-Transaction call. Runs inside the tenant's
            # context so ``live_mode`` reflects THIS tenant's Viva
            # account, not demo.
            ip_match, observed_ip = _check_source_ip(request)
            if ip_match:
                logger.info(
                    "Viva webhook IP %s matches Viva range", observed_ip
                )
            else:
                logger.info(
                    "Viva webhook from non-Viva IP %s — authenticated by "
                    "the transaction API as always",
                    observed_ip,
                )

            response = process()

        if response.status_code != 500:
            if multi:
                logger.warning(
                    "Viva webhook: %s matched %d tenants; "
                    "processed in the one that verified (schema=%s)",
                    subject,
                    len(candidates),
                    tenant.schema_name,
                )
            return response
        last_response = response
        if multi:
            # Only interesting on a collision — the single-tenant path
            # 500s for ordinary transient verification failures too.
            logger.warning(
                "Viva webhook: candidate tenant schema=%s did not verify "
                "the transaction for %s — trying next candidate",
                tenant.schema_name,
                subject,
            )

    if multi:
        logger.error(
            "Viva webhook: %s matched %d tenants but NONE "
            "verified the transaction — returning 500 so Viva retries",
            subject,
            len(candidates),
        )
    return last_response
