"""Viva Account Transaction Created events: following a dispute of one of our
sales.
"""

import logging

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.translation import gettext
from djmoney.money import Money

from order.models.history import OrderHistory
from order.models.order import Order
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments import viva_settlement
from order.payments.provider import provider_amount
from order.payments.viva_provider import (
    VivaWalletPaymentProvider,
)
from order.payments.viva_status_ids import (
    VIVA_DISPUTE_LOST_STATUS_ID,
    VIVA_DISPUTE_OPEN_STATUS_IDS,
    VIVA_DISPUTE_WON_STATUS_ID,
)
from order.tasks.email import send_dispute_notification_email
from order.webhooks.viva.gift_cards import (
    _follow_gift_card_dispute,
    _viva_gift_card_purchase_for,
)
from order.webhooks.viva.reversals import (
    _record_viva_chargeback,
    _viva_charge_for,
)
from order.webhooks.viva.tenants import (
    _process_in_first_verifying_tenant,
    _resolve_tenant_candidates_for_sale,
    _sale_exists_on_unavailable_tenant,
    viva_order_code_q,
)
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)


#: Viva ``EventTypeId`` of Account Transaction Created
#: (developer.viva.com/webhooks-for-payments/account-transaction-created/):
#: fires on any wallet balance change, disputes and chargebacks among them,
#: and also on clearances, fees and payouts. Its payload carries no
#: ``OrderCode``; ``EventData.SaleTransactionId`` is "the transaction id
#: which is matched to the wallet transaction".
VIVA_ACCOUNT_TRANSACTION_CREATED = 2054


def _handle_account_transaction_event(request, event_data: dict):
    """Account Transaction Created (2054): follow a dispute of one of our
    payments.

    Everything else this event reports (clearances, fees, payouts, a sale
    that is none of ours, an event without ``SaleTransactionId``) is
    acknowledged and ignored. SubTypeIds are not interpreted: Viva
    documents no subtype for the chargeback debit itself, so the dispute is
    read from the original payment's ``StatusId`` (``M``/``MA``/``MI`` open,
    ``ML`` lost, ``MW`` won), retrieved from Viva, never from the body.
    """
    sale_id = str(event_data.get("SaleTransactionId") or "")
    if not sale_id:
        logger.info("Viva account transaction without SaleTransactionId")
        return JsonResponse({"status": "ok"})

    candidates = _resolve_tenant_candidates_for_sale(sale_id)
    if not candidates and _sale_exists_on_unavailable_tenant(sale_id):
        # Same as the payment path: Viva redelivers on a non-2xx (hourly,
        # 24 attempts), and a 200 would lose the dispute for good.
        logger.error(
            "Viva account transaction for a sale of a suspended or inactive "
            "tenant — refusing to acknowledge so Viva redelivers. "
            "Reactivate the tenant within 24h or the dispute is lost."
        )
        return JsonResponse({"status": "tenant_unavailable"}, status=503)
    if not candidates:
        logger.info(
            "Viva account transaction for a sale that is no store's payment "
            "— ignoring"
        )
        return JsonResponse({"status": "ok"})

    transaction_id = str(event_data.get("TransactionId") or "")
    return _process_in_first_verifying_tenant(
        candidates,
        request,
        subject="a dispute sale transaction",
        process=lambda: _process_dispute_event_in_tenant(
            sale_id=sale_id, transaction_id=transaction_id
        ),
    )


def _process_dispute_event_in_tenant(
    *, sale_id: str, transaction_id: str
) -> JsonResponse:
    """The dispute state of payment *sale_id* inside an active tenant schema.

    Same contract as ``_process_event_in_tenant``: the event is deduplicated
    on ``VivaWebhookEvent`` (its own ``TransactionId`` and 2054), a failed
    verification answers 500 with nothing written so the candidate loop moves
    on, and the audit row is written last.
    """

    def processed() -> bool:
        return bool(
            transaction_id
            and VivaWebhookEvent.objects.filter(
                transaction_id=transaction_id,
                event_type_id=VIVA_ACCOUNT_TRANSACTION_CREATED,
            ).exists()
        )

    if processed():
        return JsonResponse({"status": "ok"})

    try:
        with transaction.atomic():
            # Authenticate and match first: Retrieve Transaction names the
            # order code, and OrderCode AND TransactionId together are what
            # prove the sale is this order's.
            read_at = timezone.now()
            sale = viva_settlement.retrieve_transaction(sale_id)
            data = sale[1]
            order_code = data.get("order_code")
            if not order_code:
                raise RuntimeError(
                    f"Viva transaction {sale_id!r} was verified without an "
                    "orderCode — cannot match it to an order"
                )
            order = (
                Order.objects.select_for_update()
                .filter(viva_order_code_q(order_code))
                .first()
            )
            charge = (
                _viva_charge_for(order, sale_id, transaction_id, reported=sale)
                if order
                else None
            )
            if order is None or charge is None:
                purchase = _viva_gift_card_purchase_for(order_code, sale_id)
                if purchase is not None:
                    outcome = _follow_gift_card_dispute(
                        purchase,
                        data.get("raw_status") or "",
                        read_at=read_at,
                    )
                    if transaction_id and not processed():
                        VivaWebhookEvent.objects.create(
                            transaction_id=transaction_id,
                            event_type_id=VIVA_ACCOUNT_TRANSACTION_CREATED,
                            order=None,
                            order_code=str(order_code),
                            status_id=(data.get("raw_status") or "")[:4],
                            outcome=outcome,
                        )
                    return JsonResponse({"status": "ok"})
                logger.info(
                    "Viva dispute event: sale %s matches no order payment — "
                    "ignoring",
                    sale_id,
                )
                return JsonResponse({"status": "ok"})
            if processed():
                return JsonResponse({"status": "ok"})

            raw_status = data.get("raw_status") or ""
            outcome = VivaWebhookEvent.OUTCOME_SKIPPED
            if raw_status in VIVA_DISPUTE_OPEN_STATUS_IDS:
                outcome = _note_viva_dispute_opened(
                    order, charge.provider_reference, raw_status
                )
            elif raw_status == VIVA_DISPUTE_LOST_STATUS_ID:
                reported = provider_amount(data.get("amount"))
                if reported is None:
                    raise RuntimeError(
                        f"Viva transaction {sale_id} carries no readable amount"
                    )
                claimed = abs(reported)
                outcome = _record_viva_chargeback(
                    order,
                    charge,
                    Money(
                        claimed,
                        data.get("currency") or charge.amount.currency,
                    ),
                )
            elif raw_status == VIVA_DISPUTE_WON_STATUS_ID:
                outcome = _note_viva_dispute_won(
                    order, charge.provider_reference
                )
            else:
                logger.info(
                    "Viva dispute event: sale %s has status %r, which is no "
                    "dispute state — ignoring",
                    sale_id,
                    raw_status,
                )

            if transaction_id:
                VivaWebhookEvent.objects.create(
                    transaction_id=transaction_id,
                    event_type_id=VIVA_ACCOUNT_TRANSACTION_CREATED,
                    order=order,
                    order_code=str(order_code),
                    status_id=raw_status[:4],
                    outcome=outcome or VivaWebhookEvent.OUTCOME_PROCESSED,
                )
    except RuntimeError as exc:
        logger.error("Viva dispute event processing error: %s", exc)
        return JsonResponse(
            {"error": "Internal verification error, please retry"},
            status=500,
        )
    return JsonResponse({"status": "ok"})


def _note_viva_dispute_opened(order, dispute_id: str, raw_status: str):
    """Flag *order* as disputed and tell staff, once per dispute. The flag
    is what refuses a refund while the dispute is open
    (``PaymentLedger.dispute_open``)."""

    metadata = dict(order.metadata or {})
    announced = (
        metadata.get("disputed") and metadata.get("dispute_id") == dispute_id
    )
    metadata.update(
        disputed=True, dispute_id=dispute_id, dispute_status=raw_status
    )
    order.metadata = metadata
    order.save(update_fields=["metadata"])
    if announced:
        return VivaWebhookEvent.OUTCOME_SKIPPED
    OrderHistory.log_note(
        order=order,
        note=gettext(
            "Viva Wallet dispute opened: sale transaction=%(dispute_id)s, "
            "status=%(status)s"
        )
        % {"dispute_id": dispute_id, "status": raw_status},
    )
    tenant_celery.dispatch_on_commit(
        send_dispute_notification_email,
        [order.id, dispute_id, VivaWalletPaymentProvider.code],
    )
    return None


def _note_viva_dispute_won(order, dispute_id: str):
    """Clear the dispute flag and note it, once per dispute."""

    metadata = dict(order.metadata or {})
    if metadata.get("dispute_resolved_id") == dispute_id:
        return VivaWebhookEvent.OUTCOME_SKIPPED
    metadata.pop("disputed", None)
    metadata["dispute_resolved_id"] = dispute_id
    order.metadata = metadata
    order.save(update_fields=["metadata"])
    OrderHistory.log_note(
        order=order,
        note=gettext("Viva Wallet dispute won: sale transaction=%(dispute_id)s")
        % {"dispute_id": dispute_id},
    )
    return None
