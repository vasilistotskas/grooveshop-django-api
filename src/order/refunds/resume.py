"""Which live refund attempts a request repeats, and whether they may be
called again.

The claim (``order.refunds.claim``) asks under the order lock, the refund
dialog without it; both answer by the same rules.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal
from uuid import UUID

from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.exceptions import (
    PaymentError,
)
from order.models.order import (
    Order,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.payments.payment_ledger import (
    PaymentLedger,
    is_cash_collection,
)


class RefundResume:
    @staticmethod
    def _resumable(order: Order):
        """The live attempts of *order* a repeated request may resume, oldest
        first. Cash shares are never resumed: their reference is their own
        idempotency key, and the shares of a refund by lines (``request_id``
        is set) are never matched by amount: only a named retry resumes
        them."""
        return (
            RefundAttempt.objects.live()
            .select_related("charge")
            .filter(order=order, request_id__isnull=True)
            .exclude(
                charge__kind__in=(
                    PaymentTransactionKind.COD_COLLECTION,
                    PaymentTransactionKind.OFFLINE_COLLECTION,
                )
            )
            .order_by("created_at", "id")
        )

    @classmethod
    def resumes_a_refund(
        cls,
        order: Order,
        amount: Money | None,
        *,
        retry_request_id: UUID | None = None,
        by_lines: bool = False,
    ) -> bool:
        """Whether a refund would resume live attempts rather than make a
        new refund (read without the lock, and answering as the locked path
        does): the retry of a named request by lines resumes its live shares
        (:meth:`_pending_request_shares`), a bare *amount* matches the
        attempts of :meth:`_attempts_to_resume`, and a request *by_lines*
        that is no retry is always planned fresh, never a resume. The refund
        dialog asks nothing a resume does not need, such as how cash was
        paid back."""
        if retry_request_id is not None:
            return (
                RefundAttempt.objects.live()
                .filter(order=order, request_id=retry_request_id)
                .exists()
            )
        if by_lines:
            return False
        return bool(
            cls._match_resumable(order, list(cls._resumable(order)), amount)
        )

    @classmethod
    def _attempts_to_resume(
        cls, order: Order, amount: Money | None
    ) -> list[RefundAttempt]:
        """The live attempts a request is a repeat of: the one for the same
        amount, or all of them when together they are the amount, or, for a
        refund of everything, all of them once they hold everything that was
        left."""
        pending = list(cls._resumable(order).select_for_update(of=("self",)))
        return cls._match_resumable(order, pending, amount)

    @staticmethod
    def _match_resumable(
        order: Order, pending: list[RefundAttempt], amount: Money | None
    ) -> list[RefundAttempt]:
        """Which of *pending* a request for *amount* repeats (see
        :meth:`_attempts_to_resume`)."""
        if not pending:
            return []
        if amount is None:
            return pending if PaymentLedger.refundable_value(order) <= 0 else []
        match = next(
            (a for a in pending if a.amount.amount == amount.amount), None
        )
        if match:
            return [match]
        together = sum((a.amount.amount for a in pending), Decimal(0))
        return pending if together == amount.amount else []

    @classmethod
    def _pending_request_shares(
        cls, order: Order, request_id: UUID
    ) -> list[RefundAttempt]:
        """The live PENDING shares of one refund by lines, provider shares
        first, for the retry the dialog names: nothing of any other request,
        and no share that was declined or settled."""
        shares = list(
            RefundAttempt.objects.live()
            .select_related("charge")
            .select_for_update(of=("self",))
            .filter(order=order, request_id=request_id)
            .order_by("created_at", "id")
        )
        if not shares:
            raise PaymentError(
                _("There is no pending refund of this order to retry.")
            )
        cls._require_resumable(shares)
        return sorted(
            shares,
            key=lambda a: (a.kind == RefundAttemptKind.STORED_VALUE, a.pk),
        )

    @staticmethod
    def unresumable_reason(shares: Iterable[RefundAttempt]) -> str | None:
        """Why *shares* may not be called again, or ``None`` when they may.
        Shares the provider may already have made are only called again
        under their own key, and only while that is safe: the attempt must
        not be overdue (the provider may have forgotten the key by then, and the refund is looked up by the
        reconciliation or recorded by staff instead). A cash share has no
        provider to ask: its reference is its own key, and staff record how
        it was paid back. The one rule of the locked path
        (:meth:`_require_resumable`) and of what the dialog offers. Only
        shares still PENDING are judged: a settled or declined share of
        the request is never called again, whatever its kind."""
        for attempt in shares:
            if attempt.status != RefundAttemptStatus.PENDING:
                continue
            charge = attempt.charge
            if charge is not None and is_cash_collection(charge):
                return str(
                    _(
                        "Part of this refund was paid back in cash and its "
                        "outcome is not recorded yet. Cash is never "
                        "repeated: record how it was paid back with Record "
                        "refund outcome on the order."
                    )
                )
            if attempt.is_overdue:
                return str(
                    _(
                        "A refund of this amount was sent to the "
                        "payment provider a while ago and its result is "
                        "still not known. It is looked up automatically; "
                        "if it stays unknown, record its outcome with "
                        "Record refund outcome on the order before "
                        "trying again."
                    )
                )
        return None

    @classmethod
    def _require_resumable(cls, shares: Sequence[RefundAttempt]) -> None:
        """Refuse to call *shares* again when :meth:`unresumable_reason`
        says so."""
        if reason := cls.unresumable_reason(shares):
            raise PaymentError(reason)
