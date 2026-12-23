"""Refunds: ``RefundService`` is the one place a refund is made.

``refund_order`` is its entry point (the staff Refund action and
``CheckoutService``'s cancellation call it). It runs three steps, each in a
module of its own: the claim (``order.refunds.claim``, one transaction under
the order lock), the payout (``order.refunds.payout``, no transaction open
while a provider answers) and the booking (``order.refunds.booking``, under
the lock again).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from djmoney.money import Money

from order.models.item import OrderItem
from order.models.order import (
    Order,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptStatus,
    RefundReason,
)
from order.models.withdrawal import OrderWithdrawal
from order.refunds.claim import RefundClaim
from order.refunds.payout import RefundPayout, _ShareDeclined, _StoredReturned
from order.signals import (
    refund_attempt_declined,
)


@dataclass(frozen=True, slots=True)
class RefundResult:
    """What one ``RefundService.refund_order`` call paid back.

    A refund can be split across the payments of an order, one provider
    call each, and a later one can be declined after an earlier one went
    through. ``refunded`` is therefore the money that actually moved (and
    is in the ledger), never a yes/no: a caller that only learns "failed"
    would tell staff nothing was refunded when part of it was.

    ``declined`` is the provider's answer for the share it did not make,
    ``None`` when every share was. Its ``error`` can carry raw provider
    text, so it is for logs and staff screens, never for a customer.
    """

    refunded: Money
    refund_ids: tuple[str, ...] = ()
    declined: dict[str, Any] | None = None
    #: What went back onto gift cards and points (no provider moved it).
    stored: Money | None = None

    @property
    def complete(self) -> bool:
        """Every share of the refund was made."""
        return self.declined is None

    @property
    def value_returned(self) -> Money:
        """Everything that went back: the provider's money and the value
        returned onto gift cards and points."""
        return self.refunded + (self.stored or Money(0, self.refunded.currency))

    @property
    def paid_something(self) -> bool:
        return self.value_returned.amount > 0


class RefundService:
    @classmethod
    def refund_order(
        cls,
        order: Order,
        amount: Money | None = None,
        reason: str = "",
        *,
        repayment_reference: str = "",
        lines: Sequence[tuple[OrderItem, int]] = (),
        include_shipping: bool = False,
        reason_code: str = "",
        retry_request_id: UUID | None = None,
        withdrawal: OrderWithdrawal | None = None,
    ) -> RefundResult:
        """Refund ``amount`` of what *order* paid, or everything still
        refundable when ``amount`` is ``None``.

        **By lines.** With ``lines`` (``(item, units)`` pairs) and/or
        ``include_shipping`` the amount is derived from the order's frozen
        figures (``order.refunds.refund_lines``: price, ``discount_allocation`` and
        ``vat_rate`` of the units, the shipping split over the rates as the
        receipt splits it) and ``amount`` must not be given. No line can be
        refunded past what was sold less what earlier line refunds paid
        back. Each share stores the lines it pays for as its own
        ``CreditAllocation`` rows (``_allocate_lines_claim``), so its credit
        document (myDATA 11.4) carries exactly their VAT rates. A bare ``amount`` is a goodwill
        refund and is credited in proportion over the receipt's rates.
        ``reason_code`` is a ``RefundReason`` and ``reason`` the note that
        goes with it. A request by lines is always planned fresh; the only
        way to resume one is ``retry_request_id``, the ``request_id`` of a
        refund by lines with live PENDING shares (a provider call whose
        outcome is unknown): those shares are called again under their own
        idempotency keys, and nothing else is claimed.

        ``withdrawal`` names the statement (``OrderWithdrawal``) the lines
        are refunded for: every share records it (``RefundAttempt
        .withdrawal``), so the units are the statement's own and are not
        counted beside it (``order.withdrawals.service``). It needs lines,
        all of them on the statement and within the units it has left
        (``refund_lines.statement_refund_room``), and an ACCEPTED statement of this
        order; a goodwill amount, the shipping alone and a retry are
        refused.

        A payment a provider captured is refunded through that provider.
        Cash a courier collected on delivery (a ``COD_COLLECTION`` row) has
        no provider to refund it: the merchant pays the customer back
        themselves, and ``repayment_reference`` (a bank transfer id, say) is
        how they say so. It is required exactly when the refund touches
        such cash, checked before any provider is called, and is the
        idempotency key of that share: the same reference cannot book the
        same cash twice. Each share, either way, is one REFUND row and one
        ``order_refunded``, so the credit note and everything else that
        listens run as they do for a provider refund.

        Three steps, so that no database transaction is open while a
        provider answers (a connection idle in a transaction is killed
        after ten seconds, and the refund would be made at the provider
        and lost here):

        1. **Claim**, under the order lock and committed: what can be
           refunded is read from the payment ledger (received minus
           refunded, payment by payment, less what live attempts hold), the
           request is checked against it (G0280: never past it), and each
           share becomes a ``RefundAttempt`` whose amount is reserved and
           whose key the provider receives.
        2. **Call** the provider, with no transaction open.
        3. **Record**, under the lock again: the refund the provider
           accepted becomes a ``PaymentTransaction`` and ``payment_status``
           follows from the ledger's sums (``LedgerEntries.record_refund``).

        A request that matches an attempt still pending (a double click, a
        retry after a crash or a timeout) reuses it, key included, so the
        provider returns the refund it already made. An overdue attempt is
        never called again: the provider may have forgotten its key, so the
        reconciliation looks the refund up instead.

        Returns what was paid back. A refund split across payments can be
        declined part-way: the shares already made stay recorded and are
        reported in ``refunded``, and ``declined`` holds the provider's
        answer for the one that was not (``RefundResult``). A share whose
        outcome is unknown (a timeout) is reported declined with
        ``outcome_unknown``; its attempt stays pending until the provider's
        webhook or a retry settles it.
        """
        reference = repayment_reference.strip()
        reason = cls.reason_text(reason_code, reason)
        attempts, declined, resumed = RefundClaim._claim_refund(
            order,
            amount,
            reason,
            reference,
            requested=cls._requested_units(lines),
            include_shipping=include_shipping,
            reason_code=reason_code,
            retry_request_id=retry_request_id,
            withdrawal=withdrawal,
        )
        if declined is not None:
            return RefundResult(
                refunded=Money(0, order.amount_due.currency),
                declined=declined,
            )

        refunded = stored = Money(0, attempts[0].amount.currency)
        refund_ids: list[str] = []
        declined = None
        for attempt in attempts:
            share = RefundPayout._make_refund(
                order, attempt, reason, reference, resumed=resumed
            )
            if isinstance(share, _ShareDeclined):
                declined = share.declined
                break
            if isinstance(share, _StoredReturned):
                stored += share.amount
                continue
            refunded += share.paid_back
            refund_ids.append(share.refund_id)
        if isinstance(share, _ShareDeclined):
            if not resumed:
                # What the earlier shares paid back is recorded and stays so;
                # the later ones were never called, so they hold nothing back.
                # Resumed shares were all sent before and may have refunded:
                # they stay pending for the next retry or the reconciliation.
                RefundAttempt.objects.filter(
                    pk__in=[a.pk for a in attempts],
                    status=RefundAttemptStatus.PENDING,
                    refund__isnull=True,
                ).exclude(pk=share.attempt_pk).update(
                    status=RefundAttemptStatus.DECLINED
                )
            refund_attempt_declined.send(sender=RefundAttempt, attempt=attempt)

        return RefundResult(
            refunded=refunded,
            refund_ids=tuple(refund_ids),
            declined=declined,
            stored=stored,
        )

    @staticmethod
    def reason_text(reason_code: str, note: str) -> str:
        """The reason as it is written on the ledger and in the history:
        the category's label, then the note."""
        note = note.strip()
        if not reason_code:
            return note
        label = str(RefundReason(reason_code).label)
        return f"{label}: {note}" if note else label

    @staticmethod
    def _requested_units(
        lines: Sequence[tuple[OrderItem, int]],
    ) -> dict[int, int]:
        """Order line pk to the units asked for (a line named twice adds)."""
        requested: dict[int, int] = {}
        for item, units in lines:
            requested[item.pk] = requested.get(item.pk, 0) + units
        return requested
