"""Viva payment events: the commission (Transaction Price Calculated) and a
failed payment.
"""

import logging

from djmoney.money import Money

from order.enum.payment_transaction import (
    PaymentFeeSource,
)
from order.enum.status import (
    SETTLED_PAYMENT_STATUSES,
    PaymentStatus,
)
from order.models.history import OrderHistory
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments import viva_settlement
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_events import publish_payment_status
from order.payments.provider import alpha_currency, provider_amount
from order.payments.retired_payments import is_retired
from order.payments.viva_provider import (
    VivaWalletPaymentProvider,
)
from order.webhooks.viva.verification import _verify_viva_terminal_transaction

logger = logging.getLogger(__name__)


#: Viva ``EventTypeId`` of Transaction Price Calculated: the commission Viva
#: withdrew for a payment.
VIVA_TRANSACTION_PRICE_CALCULATED = 1799


def _handle_transaction_price_calculated(
    order, event_data, transaction_id, *, reported=None
):
    """Record the commission Viva withdrew for a payment (event 1799).

    ``TotalCommission`` is the interchange fee, the ISV fee and Viva's own
    fee together, in major units of ``CurrencyCode``
    (developer.viva.com/webhooks-for-payments/transaction-price-calculated).
    It lands on the ledger row of the payment as its ``fee``, the provider's
    own figure, so the profit report can count what the payment cost.
    ``Interchange`` is not read: Viva's own samples disagree on its sign, and
    the total is all the report needs.

    Verified like every other event: the transaction is retrieved from Viva
    with this tenant's credentials and must carry one of the order's own
    order codes, so a forged body, or another store's transaction, records
    nothing (a ``RuntimeError`` answers 500, and the candidate loop moves on).
    Returns ``OUTCOME_SKIPPED`` when the report is unusable; ``None`` when the
    fee was written, or kept for the payment row that does not exist yet.
    """

    if not transaction_id:
        logger.error(
            "Viva webhook event %s missing TransactionId for order %s: "
            "cannot verify, no fee recorded",
            VIVA_TRANSACTION_PRICE_CALCULATED,
            order.id,
        )
        return VivaWebhookEvent.OUTCOME_SKIPPED

    _status, verified_data = (
        reported
        if reported is not None
        else viva_settlement.retrieve_transaction(transaction_id)
    )
    if not viva_settlement.transaction_belongs_to_order(order, verified_data):
        logger.error(
            "Viva transaction %s is none of order %s's payments: no fee "
            "recorded",
            transaction_id,
            order.id,
        )
        return VivaWebhookEvent.OUTCOME_SKIPPED

    # The commission fields only, never the whole body: the allowlist the
    # webhook log keeps for every event (no merchant or reseller ids).
    reported = {
        name: event_data.get(name)
        for name in ("CurrencyCode", "TotalCommission", "Interchange", "IsvFee")
    }
    logger.info(
        "Viva transaction price calculated for order %s: %s", order.id, reported
    )
    currency = alpha_currency(event_data.get("CurrencyCode"))
    commission = provider_amount(event_data.get("TotalCommission"))
    if currency is None or commission is None or commission < 0:
        logger.error(
            "Viva transaction %s reports no usable commission for order %s: %s",
            transaction_id,
            order.id,
            reported,
        )
        return VivaWebhookEvent.OUTCOME_SKIPPED

    # A report that comes before the payment webhook has booked the charge
    # is kept by the ledger and written when that row is recorded: answering
    # it with a skip would dedup the event and lose the fee for good.
    LedgerEntries.record_fee(
        provider=VivaWalletPaymentProvider.code,
        reference=transaction_id,
        fee=Money(commission, currency),
        source=PaymentFeeSource.VIVA_TRANSACTION_PRICE,
    )
    return None


def _handle_payment_failed(order, event_data, transaction_id, *, reported=None):

    logger.info(
        "Viva Wallet payment failed for order %s",
        order.id,
    )

    if reported is None:
        reported = (
            viva_settlement.retrieve_transaction(transaction_id)
            if transaction_id
            else (None, {})
        )

    # Verify FIRST, settled-guard second. The multi-tenant candidate loop
    # rests on one invariant: a tenant that does not own the transaction
    # cannot answer anything but 500, because Retrieve-Transaction fails
    # against its credentials. Returning early — for any reason — before
    # verification breaks that. A merchant can plant another tenant's
    # orderCode in their own order's metadata (which is why candidates are
    # a LIST), so an already-settled order on the wrong tenant would
    # short-circuit here, write the audit row into that tenant's schema,
    # and hand Viva a 200. The real owner never sees the event and Viva
    # does not redeliver after a 200.
    if not _verify_viva_terminal_transaction(
        f"order {order.id}",
        transaction_id,
        {PaymentStatus.FAILED, PaymentStatus.CANCELED},
        "payment_failed",
        order=order,
        reported=reported,
    ):
        return VivaWebhookEvent.OUTCOME_SKIPPED

    # Guard: a stale or out-of-order "payment failed" Viva event must not
    # overwrite a financially settled state.  Viva does NOT guarantee
    # delivery order.
    if order.payment_status in SETTLED_PAYMENT_STATUSES:
        logger.warning(
            "Ignoring stale payment_failed (Viva) for order %s: "
            "payment_status already %s",
            order.id,
            order.payment_status,
        )
        return VivaWebhookEvent.OUTCOME_SKIPPED

    # Nor may an attempt on a page from before staff changed its pay way
    # (``order.payments.retired_payments``). The page is the one Viva names
    # for the transaction, never the one the event does.
    _status, verified_data = reported
    if is_retired(order, verified_data["order_code"]):
        logger.info(
            "Ignoring payment_failed (Viva) for order %s: its pay way was "
            "changed since",
            order.id,
        )
        return VivaWebhookEvent.OUTCOME_SKIPPED

    previous_payment_status = order.payment_status
    order.payment_status = PaymentStatus.FAILED
    order.save(update_fields=["payment_status"])

    OrderHistory.log_payment_update(
        order=order,
        previous_value={"payment_status": previous_payment_status},
        new_value={
            "payment_status": PaymentStatus.FAILED,
            "payment_id": transaction_id,
            "provider": "viva_wallet",
        },
    )

    publish_payment_status(order)
