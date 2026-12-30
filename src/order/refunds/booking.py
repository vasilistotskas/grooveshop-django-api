"""Booking a refund: the one place a refund that was made becomes a ledger
row, for the refunds this app makes and for those a provider reports.

Every booking runs under the order lock its caller holds, or takes
(``book_share``), and commits the row, the attempt it fulfils and the
order's allocation together. Refund reconciliation books a settled share
through ``book_share``. The staff note of a refund that was not made is
written here too.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from django.db import transaction
from djmoney.money import Money

from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import records as credit_records
from order.accounting.credit_allocation import reversals as credit_reversals
from order.enum.payment_transaction import PaymentTransactionKind
from order.models.history import OrderHistory
from order.models.order import (
    Order,
)
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptStatus,
)
from order.payments.ledger_entries import LedgerEntries
from order.payments.overcharge import Overcharge
from order.payments.payment_ledger import (
    MANUAL_REFUND_PROVIDER,
)
from order.signals import (
    order_refund_reversed,
    order_refunded,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _SharePaid:
    """A share of a refund the provider made and the ledger holds."""

    attempt_pk: int
    paid_back: Money
    refund_id: str


class RefundBooking:
    @staticmethod
    def announce_reported_refund(
        order: Order,
        *,
        previous_payment_status: str,
        amount: Money,
        refund_row: PaymentTransaction,
        details: dict[str, object],
    ) -> None:
        """Announce a refund a provider's webhook reported and
        :meth:`book_refund` took (``created``): the payment history entry,
        then ``order_refunded`` once for its ledger row.

        *previous_payment_status* is what ``order.payment_status`` was before
        the booking; the entry's new status is read from the order. *details*
        are the provider's own fields of the entry (the refund id, the
        amount). A refund this app made is announced by
        :meth:`book_share`, which has no history entry of its own.
        """
        OrderHistory.log_payment_update(
            order=order,
            previous_value={"payment_status": previous_payment_status},
            new_value={"payment_status": order.payment_status, **details},
        )
        order_refunded.send(
            sender=Order, order=order, amount=amount, refund=refund_row
        )

    @staticmethod
    def book_refund(
        order: Order,
        *,
        charge: PaymentTransaction,
        amount: Money,
        reference: str,
        description: str = "",
        provider: str | None = None,
        attempt: RefundAttempt | None = None,
        match_attempt: bool = True,
    ) -> tuple[PaymentTransaction, bool]:
        """Book a refund of *amount* on *charge* under *reference* as one
        unit: the ledger row and ``order.payment_status``
        (``LedgerEntries.record_refund``), the attempt it fulfils, the
        allocation of the order's sources and the overcharge flag. Every
        refund path books here: the refunds this app makes, and those a
        provider reports.

        *attempt* is the claim this refund fulfils. A refund booked without
        one (a provider's webhook) settles the oldest PENDING attempt on the
        charge for the same amount, whatever its age, so the attempt that
        made it cannot book it a second time (``LedgerEntries.settle_attempt``).
        A caller that knows the refund names an attempt which is not live
        passes ``match_attempt=False``: the refund is then nobody's claim,
        and no other attempt of the same amount may take it.

        A refund the ledger already holds writes no row, leaves
        ``payment_status`` and the order's allocation as they are, and
        returns ``created=False``; an *attempt* passed with it is still
        settled against that row (or dropped, when the row answers another
        attempt).
        """
        row, created = LedgerEntries.record_refund(
            order,
            charge=charge,
            amount=amount,
            reference=reference,
            description=description,
            provider=provider,
        )
        if attempt is None and created and match_attempt:
            attempt = (
                RefundAttempt.objects.live()
                .filter(charge=charge, amount=amount)
                .order_by("created_at", "id")
                .first()
            )
        if attempt is not None:
            if LedgerEntries.settle_attempt(attempt, row):
                credit_records.link_attempt(attempt, row)
            else:
                # The refund is another attempt's and carries that attempt's
                # allocation: this one's money did not move, so it holds no
                # room and owes no credit.
                credit_records.drop(refund_attempt=attempt)
        if created:
            # Whoever booked it, the order's unallocated sources are decided
            # now, oldest first: a refund nobody claimed (a provider's
            # webhook, a dashboard refund) over the headroom of this moment.
            credit_allocation.allocate_order(order)
            Overcharge.sync_overcharge(order, row)
        return row, created

    @classmethod
    def book_cod_refund(
        cls,
        order: Order,
        *,
        collection: PaymentTransaction,
        amount: Money,
        reference: str,
        description: str = "",
        attempt: RefundAttempt | None = None,
    ) -> tuple[PaymentTransaction, bool]:
        """Book that the merchant paid *amount* of the cash *collection*
        back to the customer themselves, under *reference* (how: a bank
        transfer id). The same booking as any refund (:meth:`book_refund`)."""
        return cls.book_refund(
            order,
            charge=collection,
            amount=amount,
            reference=LedgerEntries.cod_refund_reference(
                order, collection, reference
            ),
            description=description,
            provider=MANUAL_REFUND_PROVIDER,
            attempt=attempt,
        )

    @classmethod
    def book_refund_reversal(
        cls,
        order: Order,
        *,
        charge: PaymentTransaction,
        amount: Money,
        reference: str,
        description: str = "",
    ) -> tuple[PaymentTransaction, bool]:
        """Book that a refund the ledger counted was reported failed by the
        provider (``LedgerEntries.record_refund_reversal``), then free its
        allocation, re-derive the overcharge flag and send
        ``order_refund_reversed``."""
        row, created = LedgerEntries.record_refund_reversal(
            order,
            charge=charge,
            amount=amount,
            reference=reference,
            description=description,
        )
        if created:
            refunded = PaymentTransaction.objects.filter(
                provider=charge.provider,
                provider_reference=reference,
                kind=PaymentTransactionKind.REFUND,
            ).first()
            if refunded is not None:
                credit_reversals.free_reversed(refunded)
            Overcharge.sync_overcharge(order, row)
            order_refund_reversed.send(sender=cls, order=order)
        return row, created

    @staticmethod
    def _note_refund_declined(
        order: Order, provider_code: str, response: dict[str, Any]
    ) -> None:
        """Leave the reason a refund was not made where staff look.

        Nothing is recorded for it, and a caller may only log the outcome
        (the admin cancel action once dropped it altogether), so the reason
        goes in the order's history. A refund whose outcome is unknown (the
        provider did not answer) says so: it may have been made, and its
        webhook records it. ``NOTE`` rows are not customer-visible
        (``CUSTOMER_VISIBLE_HISTORY_TYPES``), which matters because the
        provider's own wording goes in."""

        details = response.get("details")
        outcome = (
            "has an unknown outcome (it may have been made; the provider's "
            "webhook records it, check its dashboard before trying again)"
            if response.get("outcome_unknown")
            else "was not processed"
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"Refund via {provider_code} {outcome}: "
                f"{response.get('error')}"
                + (f" ({details})" if details else "")
            ),
        )

    @classmethod
    def book_share(
        cls,
        order: Order,
        attempt: RefundAttempt,
        paid_back: Money,
        refund_id: str | None,
        reason: str,
        reference: str = "",
    ) -> _SharePaid:
        """Step 3 of :meth:`RefundService.refund_order` for one share, and the one place
        a refund the provider made becomes a ledger row: under the order
        lock, the refund is recorded (*refund_id* is the provider's id, or
        ``None`` for cash paid back by the merchant under *reference*), the
        attempt settles and ``order_refunded`` fires. Also what resolves an
        attempt whose outcome was unknown (``order.refunds.refund_reconciliation``)."""
        charge = attempt.charge
        with transaction.atomic():
            Order.objects.select_for_update().values_list("pk", flat=True).get(
                pk=order.pk
            )
            settled = RefundAttempt.objects.select_for_update().get(
                pk=attempt.pk
            )
            if settled.status == RefundAttemptStatus.SETTLED:
                # The provider's webhook booked this refund while the call
                # was in flight; booking it again would count it twice.
                return _SharePaid(
                    attempt.pk, paid_back, settled.refund.provider_reference
                )
            # Only a PENDING attempt is a claim to fulfil. One declined
            # while the provider was asked (staff marked it not made) is
            # never revived: if the money moved anyway it is booked as a
            # refund nobody claimed, which the allocation then decides.
            claim = (
                settled
                if settled.status == RefundAttemptStatus.PENDING
                else None
            )
            if refund_id is None:
                row, created = cls.book_cod_refund(
                    order,
                    collection=charge,
                    amount=paid_back,
                    reference=reference,
                    description=reason,
                    attempt=claim,
                )
                refund_id = row.provider_reference
            else:
                row, created = cls.book_refund(
                    order,
                    charge=charge,
                    amount=paid_back,
                    reference=refund_id,
                    description=reason,
                    attempt=claim,
                    match_attempt=claim is not None,
                )
            if created:
                # One signal per refund the ledger took, so a failure on a
                # later payment leaves nothing unannounced.
                order_refunded.send(
                    sender=cls,
                    order=order,
                    amount=paid_back,
                    reason=reason,
                    refund=row,
                )
                logger.info("Order %s refunded %s", order.id, paid_back)
        return _SharePaid(attempt.pk, paid_back, refund_id)
