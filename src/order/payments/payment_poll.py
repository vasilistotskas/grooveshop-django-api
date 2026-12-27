"""Payment polling: asking the provider where an order's payment stands.

``PaymentPollService`` records what the provider reports for an open
payment, and settles a Stripe payment the provider reports as made through
``PaymentSettlementService.handle_payment_succeeded``, as the webhook does.
The order's payment status endpoint and the Stripe settlement module call it.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from giftcard.models import GiftCardPurchase
from order.enum.status import SETTLED_PAYMENT_STATUSES, PaymentStatus
from order.exceptions import OrderHasNoPaymentError
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.payments import payment as payment_module
from order.payments.service import PaymentSettlementService
from order.payments.stripe_provider import StripePaymentProvider
from order.signals import order_stripe_payment_polled

logger = logging.getLogger(__name__)

# What a poll of the provider records for each status it reports
# (``PaymentPollService._apply_polled_payment_status``): an open payment's state
# only. A canceled attempt is a failed one, since the order is still open;
# COMPLETED settles through ``handle_payment_succeeded``; a refunded state is
# the ledger's, so a status missing here is never written by a poll.
_POLLED_STATUS_RECORDED: dict[PaymentStatus, PaymentStatus] = {
    PaymentStatus.PENDING: PaymentStatus.PENDING,
    PaymentStatus.PROCESSING: PaymentStatus.PROCESSING,
    PaymentStatus.FAILED: PaymentStatus.FAILED,
    PaymentStatus.CANCELED: PaymentStatus.FAILED,
}


class PaymentPollService:
    @classmethod
    def _apply_polled_payment_status(
        cls, order: Order, payment_status_enum: PaymentStatus
    ) -> None:
        """Record where a POLLED payment attempt stands, unless the order
        is settled.

        Polling reports the provider's view of the payment, which is not
        the order's view of the money. A Stripe PaymentIntent stays
        ``succeeded`` after the charge is refunded, so a settled order
        polled by anyone — including a customer opening the order page,
        which reaches this through the read-only ``payment_status``
        action — would be written back to COMPLETED and lose the refund.

        Same rule the webhook handlers already follow: a settled state is
        final, and the row is re-read under lock so a concurrent webhook
        either lands first or is seen.

        A poll records only an open payment's state
        (``_POLLED_STATUS_RECORDED``). A canceled attempt is a FAILED one:
        CANCELED is the payment state of a closed order
        (``Order.settle_unpaid_payment``), and on an open order it is
        settled, so the sweep never closed the order and its stock stayed
        reserved, a later success was ignored as stale, and a retry was the
        only way out (#697). FAILED keeps the order payable and is swept
        after ``ORDER_AUTO_CANCEL_FAILED_PAYMENT_MINUTES``. A refunded state
        is the ledger's to derive from the refunds it booked, so a poll
        never writes one.
        """
        recorded = _POLLED_STATUS_RECORDED.get(payment_status_enum)
        if recorded is None:
            logger.warning(
                "Not recording polled payment status %s for order %s: "
                "a poll records only an open payment's state",
                payment_status_enum,
                order.id,
            )
            return
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            if locked.payment_status in SETTLED_PAYMENT_STATUSES:
                logger.warning(
                    "Ignoring polled payment status %s for order %s: "
                    "payment_status already settled as %s",
                    payment_status_enum,
                    order.id,
                    locked.payment_status,
                )
                order.refresh_from_db(fields=["payment_status"])
                return
            if recorded == locked.payment_status:
                order.refresh_from_db(fields=["payment_status"])
                return
            logger.info(
                "Updating order %s payment status from %s to %s "
                "(provider reports %s)",
                order.id,
                locked.payment_status,
                recorded,
                payment_status_enum,
            )
            locked.payment_status = recorded
            locked.save(update_fields=["payment_status"])
            order.refresh_from_db(fields=["payment_status"])

    @classmethod
    def get_payment_status(
        cls,
        order: Order,
        update_order: bool = True,
    ) -> tuple[PaymentStatus, dict[str, Any]]:
        """Ask the provider where the order's payment stands and record it.

        Returns what the provider reported. Raises
        ``PaymentStatusUnavailableError``, having written nothing, when the
        provider could not be asked: the order keeps its state and the
        caller asks again later.
        """
        payment_id = order.payment_id
        if not payment_id:
            raise OrderHasNoPaymentError(_("This order has no payment ID."))

        if not order.pay_way:
            raise OrderHasNoPaymentError(
                _("This order has no payment method configured.")
            )

        provider = payment_module.get_payment_provider(
            order.pay_way.provider_code
        )
        payment_status_enum, status_data = provider.get_payment_status(
            payment_id=payment_id
        )

        if update_order and payment_status_enum != order.payment_status:
            if payment_status_enum == PaymentStatus.COMPLETED:
                cls.settle_polled_completion(order, payment_id, status_data)
            else:
                cls._apply_polled_payment_status(order, payment_status_enum)
        if update_order and payment_status_enum == PaymentStatus.COMPLETED:
            # An order paid already may still be unconfirmed: the sight of
            # its payment confirms it (a no-op otherwise).
            OrderLifecycleService.confirm(order)

        return payment_status_enum, status_data

    @classmethod
    def settle_polled_completion(
        cls, order: Order, payment_id: str, status_data: dict[str, Any]
    ) -> None:
        """Settle an order the provider reports as paid, through the same
        handler the webhook uses. *payment_id* is the order's
        ``payment_id``, which the caller has read and found set.

        A poll used to write ``COMPLETED`` straight onto the row: no
        amount check, no ledger charge, no status advance and no
        confirmation, and whatever intent the order carried was believed.
        Now only a Stripe intent that no gift-card purchase holds settles,
        and it does so through ``handle_payment_succeeded`` (amount
        compared with the order, charge booked, status advanced), then
        announces exactly as the webhook does
        (``order_stripe_payment_polled``). Any other provider's
        settlement is its own webhook's.
        """

        if (
            order.pay_way.provider_code != StripePaymentProvider.code
            or GiftCardPurchase.objects.filter(payment_id=payment_id).exists()
        ):
            logger.info(
                "Not settling order %s from a poll: its payment is settled "
                "by its provider's webhook",
                order.id,
            )
            return
        amount = status_data.get("amount")
        currency = status_data.get("currency")
        if amount is None or not currency:
            return
        outcome = PaymentSettlementService.handle_payment_succeeded(
            payment_id,
            captured=Money(Decimal(str(amount)), currency),
        )
        order_stripe_payment_polled.send(
            sender=cls, outcome=outcome, payment_intent_id=payment_id
        )
        if outcome is not None:
            order.refresh_from_db()
