"""The claim, step 1 of a refund: what is asked is checked against what the
ledger and the receipt still hold, and reserved as ``RefundAttempt`` rows.

One transaction under the order lock, committed before any provider is
called. The refund dialog asks ``asks_repayment_reference`` without the lock.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import pieces as credit_pieces
from order.enum.status import PaymentStatus
from order.enum.withdrawal import OrderWithdrawalStatus
from order.exceptions import (
    DisputeOpenError,
    PaymentError,
)
from order.models.order import (
    Order,
)
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
)
from order.models.withdrawal import OrderWithdrawal
from order.payments import payment as payment_module
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import (
    REPAYMENT_REFERENCE_MAX_LENGTH,
    PaymentLedger,
    is_cash_collection,
)
from order.payments.stored_value import StoredValues
from order.refunds.booking import RefundBooking
from order.refunds.claim_allocation import RefundClaimAllocation
from order.refunds.refund_lines import plan_pieces, statement_refund_room
from order.refunds.resume import RefundResume

# The payment statuses of an order money was taken for, whether or not it
# has been paid back since. A refund looks for a payment the ledger lacks
# only on one of these: an unpaid order has none to find.
_PAID_PAYMENT_STATUSES: frozenset[str] = frozenset(
    {
        PaymentStatus.COMPLETED,
        PaymentStatus.PARTIALLY_REFUNDED,
        PaymentStatus.REFUNDED,
    }
)


class RefundClaim:
    @staticmethod
    def _nothing_to_refund(order: Order, payment_status: str) -> StrOrPromise:
        """Why *order*, whose payment status is *payment_status*, has no
        refundable payment."""
        if (
            PaymentLedger.captured(order)
            or StoredValues.stored_value(order).returned > 0
        ):
            return _("This order has already been refunded.")
        if payment_status in _PAID_PAYMENT_STATUSES:
            return _(
                "This order was not paid through a payment provider, so "
                "there is nothing to refund here."
            )
        if order.pay_way and order.pay_way.is_collected_on_delivery:
            return _(
                "The payment on delivery has not been collected yet, so "
                "there is nothing to refund."
            )
        return _("This order has not been paid yet.")

    @classmethod
    @transaction.atomic
    def _claim_refund(
        cls,
        order: Order,
        amount: Money | None,
        reason: str,
        reference: str,
        *,
        requested: Mapping[int, int],
        include_shipping: bool,
        reason_code: str,
        retry_request_id: UUID | None,
        withdrawal: OrderWithdrawal | None,
    ) -> tuple[list[RefundAttempt], dict[str, Any] | None, bool]:
        """Step 1 of :meth:`RefundService.refund_order`: the attempts to make, or the
        provider-less refusal to report as declined, and whether the
        attempts are resumed (they may already have been sent)."""

        # Lock before anything is read from the ledger: the remainder, the
        # attempts that hold part of it and the rows written below are one
        # step. The status is read under the lock too, not taken from the
        # caller's possibly stale ``order``.
        locked = (
            Order.objects.select_for_update()
            .values(
                "payment_status",
                "metadata",
                "closed_unpaid_at",
                "sale_restored_at",
            )
            .get(pk=order.pk)
        )
        payment_status = locked["payment_status"]
        # What the money is judged by from here on (``had_closed_unpaid``).
        order.closed_unpaid_at = locked["closed_unpaid_at"]
        order.sale_restored_at = locked["sale_restored_at"]
        # Every older source nobody allocated yet is decided before this
        # claim takes its room (``order.accounting.credit_allocation``).
        credit_allocation.allocate_order(order)

        by_lines = bool(requested) or include_shipping
        if by_lines and amount is not None:
            raise PaymentError(
                _(
                    "A refund by lines is worth what its lines are worth: "
                    "do not give an amount with them."
                )
            )
        if amount is not None and amount.amount <= 0:
            raise PaymentError(
                _("The refund amount must be greater than zero.")
            )

        if (
            not PaymentLedger.captured(order)
            and payment_status in _PAID_PAYMENT_STATUSES
        ):
            provider_code = order.pay_way.provider_code if order.pay_way else ""
            if (
                order.payment_id
                and provider_code in payment_module.registered_provider_codes()
            ):
                try:
                    charge = LedgerEntries.ensure_charge(
                        order,
                        provider_code=provider_code,
                        payment_id=order.payment_id,
                    )
                except ImproperlyConfigured as exc:
                    raise PaymentError(
                        _(
                            "This store has no credentials for the payment "
                            "provider, so the payment cannot be refunded "
                            "here."
                        )
                    ) from exc
                if charge is None:
                    declined = {
                        "error": (
                            "Could not read the amount the provider captured "
                            "for this payment."
                        )
                    }
                    RefundBooking._note_refund_declined(
                        order, provider_code, declined
                    )
                    return [], declined, False

        if PaymentLedger.dispute_open(order, locked["metadata"]):
            raise DisputeOpenError(
                _(
                    "A dispute is open on this payment and the payment "
                    "provider does not accept a refund until it is decided. "
                    "Refund once it has closed."
                )
            )

        if withdrawal is not None:
            if retry_request_id is not None:
                raise PaymentError(
                    _(
                        "A retry repeats the refund it names, statement "
                        "included: give no withdrawal statement with it."
                    )
                )
            cls._check_statement(order, withdrawal, requested)

        # A refund by lines is always planned fresh from what its lines
        # have had back (``plan_pieces``): a share that was declined holds
        # nothing, so a new request covers what is left at the current
        # charges. Only the retry of a named pending request resumes
        # attempts, and only a bare amount is matched against live ones.
        if retry_request_id is not None:
            if by_lines or amount is not None:
                raise PaymentError(
                    _(
                        "A retry repeats exactly what was asked: give no "
                        "lines, shipping or amount with it."
                    )
                )
            return (
                RefundResume._pending_request_shares(order, retry_request_id),
                None,
                True,
            )
        resumed = (
            [] if by_lines else RefundResume._attempts_to_resume(order, amount)
        )
        if resumed:
            RefundResume._require_resumable(resumed)
            return resumed, None, True

        pieces: list[credit_pieces.Piece] = []
        if by_lines:
            pieces = plan_pieces(
                order,
                requested,
                include_shipping=include_shipping,
                withdrawal=withdrawal,
                lock=True,
            )
            amount = Money(
                sum((piece.amount for piece in pieces), Decimal(0)),
                order.amount_due.currency,
            )

        # The value that can still be refunded: the provider's money, then
        # what the order paid with gift cards and points.
        provider_refundable = PaymentLedger.refundable(order)
        stored_refundable = StoredValues.stored_value_refundable(order)
        refundable = provider_refundable + stored_refundable
        if refundable <= 0:
            raise PaymentError(cls._nothing_to_refund(order, payment_status))
        if amount is not None and amount.amount > refundable:
            raise PaymentError(
                _(
                    "Refund amount ({refund}) cannot exceed the refundable "
                    "amount ({refundable})."
                ).format(refund=amount.amount, refundable=refundable)
            )

        # The provider is paid back first; only the excess goes back onto
        # gift cards and points (and in proportion to what each gave).
        currency = order.amount_due.currency
        value = refundable if amount is None else amount.amount
        provider_part = min(value, provider_refundable)
        stored_part = value - provider_part
        plan = cls._provider_plan(order, value, provider_refundable)

        # The cash shares need the merchant's word on how they were paid
        # back, and may not repeat a reference already booked. Both are
        # settled before the first provider call, so a refusal never leaves
        # a mixed refund half made.
        cash = [c for c, _share in plan if is_cash_collection(c)]
        if cash:
            if not reference:
                raise PaymentError(
                    _(
                        "Say how the cash was paid back (a bank transfer id, "
                        "for example): part of this refund returns money "
                        "collected on delivery."
                    )
                )
            if len(reference) > REPAYMENT_REFERENCE_MAX_LENGTH:
                raise PaymentError(
                    _(
                        "The repayment reference can be at most "
                        "{max_length} characters."
                    ).format(max_length=REPAYMENT_REFERENCE_MAX_LENGTH)
                )
            if any(
                LedgerEntries.has_cod_refund(order, collection, reference)
                for collection in cash
            ):
                raise PaymentError(
                    _(
                        "A refund with this reference is already recorded "
                        "for this order."
                    )
                )

        if credit_allocation.undecided(order):
            # An older refund still waits for a claim in flight to resolve
            # (``credit_allocation.allocate_order``): this claim must not
            # take the room it needs.
            raise RefundClaimAllocation._waiting_error(order)
        request_id = uuid.uuid4() if by_lines else None
        attempts = [
            RefundAttempt.objects.create(
                order=order,
                charge=charge,
                amount=share,
                reason=reason[:255],
                reason_code=reason_code,
                request_id=request_id,
                withdrawal=withdrawal,
            )
            for charge, share in plan
        ]
        if stored_part > 0:
            attempts.append(
                RefundAttempt.objects.create(
                    order=order,
                    kind=RefundAttemptKind.STORED_VALUE,
                    charge=None,
                    amount=Money(stored_part, currency),
                    reason=reason[:255],
                    reason_code=reason_code,
                    request_id=request_id,
                    withdrawal=withdrawal,
                )
            )
        RefundClaimAllocation._allocate_claim(order, attempts, pieces)
        return attempts, None, False

    @staticmethod
    def _check_statement(
        order: Order,
        withdrawal: OrderWithdrawal,
        requested: Mapping[int, int],
    ) -> None:
        """Refuse, before anything is claimed, a refund *for a statement*
        that the statement cannot take (the caller holds the order's lock;
        the statement is locked after it, the order every writer of the
        statement uses). Its lines are the statement's own units, so the
        refund must name lines, all of them on the statement, and no more
        units than its refunds have left to pay for
        (``refund_lines.statement_refund_room``: a restock made first does
        not use up the room, the goods come back before the money)."""
        locked = (
            OrderWithdrawal.objects.select_for_update()
            .filter(pk=withdrawal.pk, order=order)
            .first()
        )
        if locked is None:
            raise PaymentError(
                _("The withdrawal statement is not on this order.")
            )
        if locked.status != OrderWithdrawalStatus.ACCEPTED:
            raise PaymentError(
                _(
                    "Only an accepted withdrawal statement can be refunded, "
                    "and this one is %(status)s."
                )
                % {"status": OrderWithdrawalStatus(locked.status).label}
            )
        if not requested:
            raise PaymentError(
                _(
                    "A refund for a withdrawal statement is made by its "
                    "lines: choose the units to refund."
                )
            )
        room = statement_refund_room(order, locked)
        for item_pk, units in requested.items():
            if item_pk not in room:
                raise PaymentError(
                    _("A line to refund is not on the withdrawal statement.")
                )
            if units > room[item_pk]:
                raise PaymentError(
                    _(
                        "The withdrawal statement has only %(left)s unit(s) "
                        "of a line left to refund, and %(units)s were asked."
                    )
                    % {"left": room[item_pk], "units": units}
                )

    @staticmethod
    def _provider_plan(
        order: Order, value: Decimal, provider_refundable: Decimal
    ) -> list[tuple[PaymentTransaction, Money]]:
        provider_part = min(value, provider_refundable)
        if provider_part <= 0:
            return []
        return PaymentLedger.plan_refund(
            order, Money(provider_part, order.amount_due.currency)
        )

    @classmethod
    def asks_repayment_reference(
        cls,
        order: Order,
        amount: Money,
        *,
        by_lines: bool,
        retry_request_id: UUID | None,
    ) -> bool:
        """Whether a refund of *amount* returns money collected in cash on
        delivery and so needs the merchant's word on how it was paid back."""
        if amount.amount <= 0 or RefundResume.resumes_a_refund(
            order,
            amount,
            retry_request_id=retry_request_id,
            by_lines=by_lines,
        ):
            return False
        return any(
            is_cash_collection(charge)
            for charge, _share in cls._provider_plan(
                order, amount.amount, PaymentLedger.refundable(order)
            )
        )
