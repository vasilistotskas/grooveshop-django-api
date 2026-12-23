"""The payout, step 2 of a refund: one claimed share is paid back by its
provider, or put back onto gift cards and points, or declined.

No transaction is open while a provider answers; a share a provider made is
booked by ``order.refunds.booking``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from giftcard.services import GiftCardService
from loyalty.services import LoyaltyService
from order.accounting.credit_allocation import records as credit_records
from order.models.order import (
    Order,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.payments import payment as payment_module
from order.payments.payment_ledger import (
    PaymentLedger,
    is_cash_collection,
)
from order.payments.stored_value import StoredValues
from order.refunds.booking import RefundBooking, _SharePaid
from order.signals import (
    order_stored_value_returned,
    refund_attempt_settled,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _StoredReturned:
    """The share of a refund that went back onto gift cards and points."""

    attempt_pk: int
    amount: Money


@dataclass(frozen=True, slots=True)
class _ShareDeclined:
    """A share of a refund that was not made: the provider's answer."""

    attempt_pk: int
    declined: dict[str, Any]


class RefundPayout:
    @classmethod
    def _make_refund(
        cls,
        order: Order,
        attempt: RefundAttempt,
        reason: str,
        reference: str,
        *,
        resumed: bool,
    ) -> _SharePaid | _StoredReturned | _ShareDeclined:
        """Steps 2 and 3 of :meth:`RefundService.refund_order` for one share.

        A request that never left (``not_sent``: no credentials, no
        connection) refuses a first attempt: nothing can have moved. For a
        *resumed* attempt it says nothing about the earlier request, which
        may have refunded, so the attempt stays pending and keeps its hold."""

        if attempt.kind == RefundAttemptKind.STORED_VALUE:
            return cls._return_stored_value(order, attempt, reason)

        charge = attempt.charge
        refund_id: str | None
        if is_cash_collection(charge):
            paid_back = attempt.amount
            refund_id = None
        else:
            try:
                provider = payment_module.get_payment_provider(charge.provider)
            except ImproperlyConfigured:
                return cls._decline(
                    order,
                    attempt,
                    charge.provider,
                    cls._unsent_on_resume(
                        {
                            "error": (
                                f"No credentials for {charge.provider} on "
                                "this store."
                            ),
                            "not_sent": True,
                        },
                        resumed=resumed,
                    ),
                )
            # No transaction is open here: nothing is held while the
            # provider answers.
            response: dict[str, Any]
            success, response = provider.refund_payment(
                payment_id=charge.provider_reference,
                amount=attempt.amount,
                idempotency_key=attempt.provider_key,
            )
            if success and not response.get("refund_id"):
                # Money may have moved but nothing identifies it, so it
                # cannot be booked under a key the provider's own
                # notification would not repeat.
                return cls._decline(
                    order,
                    attempt,
                    charge.provider,
                    {
                        "error": "The provider accepted the refund without "
                        "naming it.",
                        "outcome_unknown": True,
                    },
                )
            if not success:
                return cls._decline(
                    order,
                    attempt,
                    charge.provider,
                    cls._unsent_on_resume(response, resumed=resumed),
                )
            paid_back = Money(
                Decimal(str(response["amount"])), attempt.amount.currency
            )
            refund_id = response["refund_id"]

        return RefundBooking.book_share(
            order, attempt, paid_back, refund_id, reason, reference
        )

    @classmethod
    def _return_stored_value(
        cls, order: Order, attempt: RefundAttempt, reason: str
    ) -> _StoredReturned | _ShareDeclined:
        """Step 3 of :meth:`RefundService.refund_order` for the share that goes back onto
        gift cards and points: no provider is asked, so it is one
        transaction under the order lock.

        The amount is split between the cards and the points in proportion
        to what each has not yet got back, so both are used up together and
        the last refund returns exactly what is left (no cent or point is
        lost to rounding). A share that finds nothing left to return is
        declined and noted in the order's history. Gift cards are credited first, then the points,
        both read under their own locks, so a cancel racing this refund
        cannot return the same value twice; what is owed is what the
        ledgers say, not the amount claimed.
        """

        with transaction.atomic():
            Order.objects.select_for_update().values_list("pk", flat=True).get(
                pk=order.pk
            )
            settled = RefundAttempt.objects.select_for_update().get(
                pk=attempt.pk
            )
            if settled.status == RefundAttemptStatus.SETTLED:
                return _StoredReturned(
                    attempt.pk, StoredValues.stored_returned_by(order, settled)
                )

            gift_card_part, points_part = StoredValues.split_stored_value(
                StoredValues.stored_value(order), attempt.amount.amount
            )
            gift_card = (
                GiftCardService.credit_refund(
                    order, gift_card_part, refund_attempt=settled
                )
                if gift_card_part > 0
                else Decimal(0)
            )
            points = LoyaltyService.restore_spent_points(
                order, points_part, refund_attempt=settled
            )
            if gift_card <= 0 and points <= 0:
                settled.status = RefundAttemptStatus.DECLINED
                settled.save(update_fields=["status"])
                credit_records.drop(refund_attempt=settled)
                response = {
                    "error": str(
                        _(
                            "No gift card credit or loyalty points were "
                            "left to return for this order."
                        )
                    ),
                }
                RefundBooking._note_refund_declined(
                    order, "gift cards and points", response
                )
                return _ShareDeclined(attempt.pk, response)
            settled.status = RefundAttemptStatus.SETTLED
            settled.save(update_fields=["status"])
            refund_attempt_settled.send(sender=RefundAttempt, attempt=settled)

            previous_status = order.payment_status
            order.payment_status = PaymentLedger.refund_status(order)
            order.save(update_fields=["payment_status"])
            returned = StoredValues.stored_returned_by(order, settled)
            # Only the gift cards are payment the receipt holds: points are
            # a discount and owe no credit document.
            credit_records.scale(gift_card, refund_attempt=settled)
            credit_records.scale_points(
                Decimal(returned.amount) - gift_card, refund_attempt=settled
            )
            credit_records.mark_moved(timezone.now(), refund_attempt=settled)
            order_stored_value_returned.send(
                sender=cls,
                order=order,
                amount=returned,
                gift_card=Money(gift_card, attempt.amount.currency),
                points=points,
                reason=reason,
                previous_payment_status=previous_status,
            )
            logger.info(
                "Order %s: %s back onto gift cards, %s points restored",
                order.id,
                gift_card,
                points,
            )
        return _StoredReturned(attempt.pk, returned)

    @staticmethod
    def _unsent_on_resume(
        response: dict[str, Any], *, resumed: bool
    ) -> dict[str, Any]:
        """*response* as the outcome of an attempt: a request that never
        left is a refusal of a first attempt, and an unknown outcome of a
        resumed one, whose earlier request may have refunded."""
        if resumed and response.get("not_sent"):
            return {
                **response,
                "error": (
                    "This retry was not sent; the earlier request may "
                    f"have refunded. {response.get('error', '')}"
                ).strip(),
                "outcome_unknown": True,
            }
        return response

    @classmethod
    def _decline(
        cls,
        order: Order,
        attempt: RefundAttempt,
        provider_code: str,
        response: dict[str, Any],
    ) -> _ShareDeclined:
        """The provider did not refund this share. A refusal frees what the
        attempt held; an unknown outcome (a timeout) keeps it held, because
        the refund may have been made."""
        if not response.get("outcome_unknown"):
            RefundAttempt.objects.filter(
                pk=attempt.pk, status=RefundAttemptStatus.PENDING
            ).update(status=RefundAttemptStatus.DECLINED)
        RefundBooking._note_refund_declined(order, provider_code, response)
        return _ShareDeclined(attempt.pk, response)
