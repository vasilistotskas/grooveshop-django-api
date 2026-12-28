"""The rows of the payment ledger: every write of money received, refunded,
reversed or charged back.

Every ``record_*`` method must run with the order row locked by the
caller (``select_for_update``): the sums read here and the row written
here have to be one step. Rows are keyed on the provider's own id for the movement
(``unique_payment_transaction_reference``), so a delivery repeated by the
provider records nothing the second time and says so by returning
``created=False``.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, NamedTuple

from django.db import transaction
from djmoney.money import Money

from order.enum.payment_transaction import (
    PaymentFeeSource,
    PaymentTransactionKind,
)
from order.enum.status import PaymentStatus
from order.exceptions import (
    CurrencyMismatchError,
    PaymentStatusUnavailableError,
)
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.pending_payment_fee import PendingPaymentFee
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptStatus,
)
from order.payments import payment as payment_module
from order.payments.ledger_sums import ZERO
from order.payments.overcharge import Overcharge
from order.payments.payment_ledger import (
    MANUAL_REFUND_PROVIDER,
    OFFLINE_TRANSFER_PROVIDER,
    PaymentLedger,
)
from order.payments.provider import provider_amount
from order.payments.stored_value import StoredValues
from order.signals import order_charged_back, refund_attempt_settled

logger = logging.getLogger(__name__)


class ChargebackOutcome(NamedTuple):
    """What :meth:`LedgerEntries.record_chargeback` did: the row (``None``
    when nothing was left to take), whether it is new, the amount the
    provider named, the amount recorded (capped at what the payment held)
    and what refunds and chargebacks had already taken from the payment."""

    row: PaymentTransaction | None
    created: bool
    requested: Money
    recorded: Money
    returned: Decimal


class LedgerEntries:
    @staticmethod
    def _record(
        order: Order,
        *,
        kind: PaymentTransactionKind,
        amount: Money,
        provider: str,
        reference: str,
        sync: bool = True,
        **extra,
    ) -> tuple[PaymentTransaction, bool]:
        """Write one ledger row. *sync* is off for a row whose effect on the
        overcharge flag is only known once its credit allocation is decided
        (a refund, a reversal): the caller syncs afterwards."""
        # One currency per order: every sum below adds amounts without
        # converting, so a row in another currency would be counted as if it
        # were the order's.
        if amount.currency != order.amount_due.currency:
            raise CurrencyMismatchError(
                paid=amount.currency, expected=order.amount_due.currency
            )
        row, created = PaymentTransaction.objects.get_or_create(
            provider=provider,
            provider_reference=reference,
            kind=kind,
            defaults={"order": order, "amount": amount, **extra},
        )
        if row.order_id != order.pk:
            logger.error(
                "Payment %s %s %r is already recorded for order %s, not "
                "order %s",
                provider,
                kind,
                reference,
                row.order_id,
                order.pk,
            )
        if created:
            LedgerEntries._apply_pending_fee(row)
            if sync:
                Overcharge.sync_overcharge(order, row)
        return row, created

    @staticmethod
    def _apply_pending_fee(row: PaymentTransaction) -> None:
        """Move a fee the provider reported before *row* existed onto it."""
        with transaction.atomic():
            pending = (
                PendingPaymentFee.objects.select_for_update()
                .filter(
                    provider=row.provider,
                    provider_reference__iexact=row.provider_reference,
                )
                .first()
            )
            if pending is None:
                return
            LedgerEntries.record_fee(
                provider=pending.provider,
                reference=pending.provider_reference,
                fee=pending.fee,
                source=PaymentFeeSource(pending.fee_source),
            )
            pending.delete()

    @classmethod
    def record_charge(
        cls, order: Order, *, amount: Money, provider: str, reference: str
    ) -> tuple[PaymentTransaction, bool]:
        """Record that *provider* captured *amount* under *reference* (the
        PaymentIntent id, the Viva transaction id)."""
        return cls._record(
            order,
            kind=PaymentTransactionKind.CHARGE,
            amount=amount,
            provider=provider,
            reference=reference,
        )

    @staticmethod
    def record_fee(
        *,
        provider: str,
        reference: str,
        fee: Money,
        source: PaymentFeeSource,
    ) -> PaymentTransaction | None:
        """Write the fee *provider* reported for the movement it knows as
        *reference*, onto that ledger row. A fee for a movement the ledger
        does not hold yet is kept (``PendingPaymentFee``) and written when
        the row is recorded, so a report that arrives first is not lost.
        ``None`` when no row carries the fee now: nothing is invented or
        converted, and a fee in another currency than the row is not written.

        The provider's latest figure replaces an earlier one, so a
        redelivered or corrected report cannot add up twice. It is the only
        update a ledger row ever gets, and it touches the fee columns alone.
        The reference is matched without regard to case, as Viva's transaction
        ids are elsewhere in this module.
        """
        if fee.amount < 0:
            raise ValueError(f"A provider fee is never negative: {fee}")
        with transaction.atomic():
            row = (
                PaymentTransaction.objects.select_for_update()
                .filter(provider=provider, provider_reference__iexact=reference)
                .first()
            )
            if row is None:
                pending = (
                    PendingPaymentFee.objects.select_for_update()
                    .filter(
                        provider=provider, provider_reference__iexact=reference
                    )
                    .first()
                )
                if pending is None:
                    PendingPaymentFee.objects.create(
                        provider=provider,
                        provider_reference=reference,
                        fee=fee,
                        fee_source=source,
                    )
                else:
                    pending.fee = fee
                    pending.fee_source = source
                    pending.save(
                        update_fields=["fee", "fee_currency", "fee_source"]
                    )
                return None
            if row.amount.currency != fee.currency:
                logger.error(
                    "Payment %s %r is %s but its fee is reported in %s: "
                    "fee not recorded",
                    provider,
                    reference,
                    row.amount.currency,
                    fee.currency,
                )
                return None
            row.fee = fee
            row.fee_source = source
            row.save(update_fields=["fee", "fee_currency", "fee_source"])
        return row

    @classmethod
    def record_cod_collection(
        cls,
        order: Order,
        *,
        amount: Money,
        provider: str,
        reference: str,
        description: str = "",
    ) -> bool:
        """Record that a courier collected *amount* in cash for *order*.
        ``False`` when the ledger holds this collection for another order:
        nothing is recorded then. *description* is of a person's word; a
        courier's own proof needs none.

        Nothing is recorded for a zero amount either: a cash-on-delivery
        order its deductions cover in full has no cash to collect.
        """
        if amount.amount <= 0:
            return True
        row, _created = cls._record(
            order,
            kind=PaymentTransactionKind.COD_COLLECTION,
            amount=amount,
            provider=provider,
            reference=reference,
            description=description[:255],
        )
        return row.order_id == order.pk

    @classmethod
    def record_offline_collection(
        cls, order: Order, *, amount: Money, reference: str, description: str
    ) -> tuple[PaymentTransaction, bool]:
        """Record that *amount* arrived off the platform (a bank transfer)
        under the bank's *reference*."""
        return cls._record(
            order,
            kind=PaymentTransactionKind.OFFLINE_COLLECTION,
            amount=amount,
            provider=OFFLINE_TRANSFER_PROVIDER,
            reference=reference,
            description=description[:255],
        )

    @staticmethod
    def mark_paid(
        order: Order, *, payment_method: str, payment_id: str | None = None
    ) -> None:
        """The payment of *order* arrived, and its row is on the ledger: the
        one step every path that settles an open order ends with.

        COMPLETED, or PARTIALLY_REFUNDED when some of the gift card or the
        points it was partly paid with had already gone back: that return
        left the payment as it was (``PaymentLedger.refund_status``), and it
        counts from the moment the rest is paid. Nothing of the money that
        just arrived can be back yet, so REFUNDED it never is. The payment
        history keeps saying COMPLETED: it records that the order was paid,
        and ``OrderHistoryQuerySet.settlements`` finds the payment by it."""
        order.mark_as_paid(payment_id=payment_id, payment_method=payment_method)
        if StoredValues.stored_value(order).returned > 0:
            order.payment_status = PaymentStatus.PARTIALLY_REFUNDED
            order.save(update_fields=["payment_status"])

    @classmethod
    def record_refund(
        cls,
        order: Order,
        *,
        charge: PaymentTransaction,
        amount: Money,
        reference: str,
        description: str = "",
        provider: str | None = None,
    ) -> tuple[PaymentTransaction, bool]:
        """Record that *charge* was refunded *amount* under *reference* (the
        provider's refund id), and bring ``order.payment_status`` in line.
        *provider* is who moved the money: the charge's own provider unless
        the refund was made outside it. The ledger row alone: a refund is
        booked, with its attempt, allocation and overcharge flag, by
        ``order.refunds.booking.RefundBooking.book_refund``.

        The status is written here, from the ledger, whoever the writer is,
        so no path decides REFUNDED or PARTIALLY_REFUNDED for itself. A
        refund the ledger already holds (the provider notifies refunds this
        app made, and redelivers events) changes nothing and returns
        ``created=False``.
        """
        row, created = cls._record(
            order,
            kind=PaymentTransactionKind.REFUND,
            amount=amount,
            provider=provider or charge.provider,
            reference=reference,
            charge=charge,
            description=description[:255],
            sync=False,
        )
        if created:
            order.payment_status = PaymentLedger.refund_status(order)
            order.save(update_fields=["payment_status"])
        return row, created

    @staticmethod
    def settle_attempt(
        attempt: RefundAttempt, refund: PaymentTransaction
    ) -> bool:
        """The ledger holds the refund *attempt* was claimed for. A refund
        row already answering another attempt is not linked twice: this one
        is settled without a link. Returns whether it linked, which decides
        the attempt's allocation (``RefundBooking.book_refund``)."""
        attempt.status = RefundAttemptStatus.SETTLED
        fields = ["status"]
        linked = (
            not RefundAttempt.objects.filter(refund=refund)
            .exclude(pk=attempt.pk)
            .exists()
        )
        if linked:
            attempt.refund = refund
            fields.append("refund")
        attempt.save(update_fields=fields)
        refund_attempt_settled.send(sender=RefundAttempt, attempt=attempt)
        return linked

    @classmethod
    def record_refund_reversal(
        cls,
        order: Order,
        *,
        charge: PaymentTransaction,
        amount: Money,
        reference: str,
        description: str = "",
    ) -> tuple[PaymentTransaction, bool]:
        """Record that a refund the ledger counted was reported failed by
        the provider (*reference* is the provider's refund id): the money
        was never paid back, so it counts as held again, and
        ``order.payment_status`` is re-derived. Nothing is written for a
        refund already reversed (providers redeliver) or when the ledger
        holds no refund on *charge* to reverse. The ledger row alone: the
        allocation and the overcharge flag follow in
        ``RefundBooking.book_refund_reversal``."""
        existing = PaymentTransaction.objects.filter(
            provider=charge.provider,
            provider_reference=reference,
            kind=PaymentTransactionKind.REFUND_REVERSAL,
        ).first()
        if existing is not None:
            return existing, False
        reversible = PaymentLedger.refunded_on(charge)
        if reversible <= 0:
            raise ValueError(
                f"Payment {charge.provider_reference} holds no refund to "
                f"reverse for {reference}"
            )
        row, created = cls._record(
            order,
            kind=PaymentTransactionKind.REFUND_REVERSAL,
            amount=Money(
                min(amount.amount, reversible), charge.amount.currency
            ),
            provider=charge.provider,
            reference=reference,
            charge=charge,
            description=description[:255],
            sync=False,
        )
        if created:
            order.payment_status = PaymentLedger.refund_status(order)
            order.save(update_fields=["payment_status"])
        return row, created

    @classmethod
    def record_chargeback(
        cls,
        order: Order,
        *,
        charge: PaymentTransaction,
        amount: Money,
        reference: str,
        description: str = "",
    ) -> ChargebackOutcome:
        """Record that a lost dispute took *amount* back out of *charge*,
        keyed on the provider's dispute id *reference*.

        Never more than the payment still holds: *amount* is capped at what
        is left of *charge* (:meth:`left_on`), because money already refunded
        or charged back cannot be taken again. Stripe reports the disputed
        amount, which should fit; Viva reports only the whole sale, so a
        payment partly refunded before the dispute is capped. A cap is
        logged. When nothing is left no row is written
        (``row`` is ``None``): the caller still tells staff.

        The money is gone, so it leaves what can be refunded: staff cannot
        refund it a second time. ``payment_status`` is NOT touched and
        ``order_refunded`` is NOT sent: nothing was paid back to the
        customer, so there is no refund email, no Meta ``Refund`` event and
        no gift-card release. The one side effect is
        ``order_charged_back``, sent when a row is new, which the loyalty
        app answers by reversing the points once refunds and chargebacks
        cover the whole payment. A dispute the ledger already holds
        (providers redeliver) changes nothing and returns ``created=False``.
        """
        left = PaymentLedger.left_on(charge)
        returned = charge.amount.amount - left
        existing = PaymentTransaction.objects.filter(
            provider=charge.provider,
            provider_reference=reference,
            kind=PaymentTransactionKind.CHARGEBACK,
        ).first()
        if existing is not None:
            return ChargebackOutcome(
                existing, False, amount, existing.amount, returned
            )

        recorded = Money(
            max(min(amount.amount, left), ZERO), charge.amount.currency
        )
        if recorded.amount < amount.amount:
            logger.warning(
                "Chargeback %s of %s on order %s exceeds the %s left on "
                "payment %s: recording %s",
                reference,
                amount,
                order.pk,
                left,
                charge.provider_reference,
                recorded,
            )
        if recorded.amount <= 0:
            return ChargebackOutcome(None, False, amount, recorded, returned)

        row, created = cls._record(
            order,
            kind=PaymentTransactionKind.CHARGEBACK,
            amount=recorded,
            provider=charge.provider,
            reference=reference,
            charge=charge,
            description=description[:255],
        )
        if created:
            order_charged_back.send(
                sender=type(order),
                order=order,
                amount=recorded,
                chargeback=row,
            )
        return ChargebackOutcome(row, created, amount, recorded, returned)

    @staticmethod
    def cod_refund_reference(
        order: Order, collection: PaymentTransaction, reference: str
    ) -> str:
        """The ledger key of a refund of *collection* paid back under
        *reference* (a bank transfer id): scoped to the order and the
        collection, so one transfer id cannot be booked twice against the
        same cash and two orders can never collide on it."""
        return f"order-{order.pk}-{collection.pk}-{reference}"

    @classmethod
    def has_cod_refund(
        cls, order: Order, collection: PaymentTransaction, reference: str
    ) -> bool:
        """Whether *collection* was already refunded under *reference*."""
        return PaymentTransaction.objects.filter(
            provider=MANUAL_REFUND_PROVIDER,
            kind=PaymentTransactionKind.REFUND,
            provider_reference=cls.cod_refund_reference(
                order, collection, reference
            ),
        ).exists()

    @classmethod
    def ensure_charge(
        cls,
        order: Order,
        *,
        provider_code: str,
        payment_id: str,
        reported: tuple[PaymentStatus, dict[str, Any]] | None = None,
    ) -> PaymentTransaction | None:
        """The ledger's CHARGE for *payment_id*, read from the provider and
        recorded when the ledger has none yet.

        Charges are recorded where a provider confirms them (the payment
        webhooks), but an order can be paid without that row: the payment
        settled while the previous release was still serving, or the
        order was created from an already-succeeded intent and its webhook
        never reached it. The first refund that needs the capture reads it
        from the provider once; from then on the ledger answers.
        *reported* is the provider's ``get_payment_status`` answer when the
        caller has read it already.

        ``None`` when the provider cannot confirm a capture (it has logged
        why): nothing is recorded and the caller refuses.
        """

        existing = PaymentTransaction.objects.filter(
            order=order,
            kind=PaymentTransactionKind.CHARGE,
            provider=provider_code,
            provider_reference=payment_id,
        ).first()
        if existing is not None:
            return existing

        if reported is None:
            try:
                reported = payment_module.get_payment_provider(
                    provider_code
                ).get_payment_status(payment_id)
            except PaymentStatusUnavailableError:
                # The provider logged why; nothing is known about the
                # capture.
                return None
        status, data = reported
        captured = provider_amount(data.get("amount"))
        provider_class = payment_module.get_payment_provider_class(
            provider_code
        )
        assert provider_class is not None
        # A capture is a positive amount: a refund (negative) named as the
        # payment is none.
        if (
            not provider_class.captured(status, data)
            or captured is None
            or captured <= 0
        ):
            logger.error(
                "Payment %s %s cannot be recorded as captured for order %s: "
                "provider says %s",
                provider_code,
                payment_id,
                order.pk,
                status,
            )
            return None
        row, _created = cls.record_charge(
            order,
            amount=Money(
                captured, data.get("currency") or order.amount_due.currency
            ),
            provider=provider_code,
            reference=payment_id,
        )
        return row
