"""The money an order holds above what it is for: how it is found, alerted and
what of it can be paid back.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import datetime
from decimal import Decimal
from typing import NamedTuple, Self

from django.db.models import (
    Q,
    QuerySet,
    Sum,
)
from django.db.models.functions import Coalesce
from django.utils import timezone
from djmoney.money import Money

from emails import send as email_send
from order.closed_unpaid import had_closed_unpaid
from order.enum.payment_transaction import (
    PaymentTransactionKind,
)
from order.models.chargeback_decision import ChargebackDecision
from order.models.credit_allocation import CreditAllocation
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.payments.ledger_sums import (
    AMOUNT,
    RECEIPT_KINDS,
    ZERO,
    rows_total,
    taken_out,
)
from order.payments.payment_ledger import (
    PAYMENT_AMOUNT_TOLERANCE,
    PaymentLedger,
)
lazy from order.emails.ops import Overcharged

logger = logging.getLogger(__name__)


class Cut(NamedTuple):
    """The moment a source of credit is judged at: the ledger as it stood just
    before it. Rows are ordered by creation, ties by id (*pk*, the row the cut
    is at). A staff decision is at no row, so none of its own moment is before
    it."""

    moment: datetime
    pk: int = 0

    @classmethod
    def at(cls, row: PaymentTransaction) -> Self:
        return cls(row.created_at, row.pk)

    def earlier(self, prefix: str = "") -> Q:
        """The ledger rows before the cut; *prefix* reaches the row from a
        related model (``"chargeback__"``)."""
        return Q(**{f"{prefix}created_at__lt": self.moment}) | Q(
            **{f"{prefix}created_at": self.moment, f"{prefix}pk__lt": self.pk}
        )


class Overcharge:
    @classmethod
    def held(cls, order: Order, *, before: Cut | None = None) -> Decimal:
        """What the ledger holds for *order* now: received, less what was
        paid back by refunds. A lost dispute is not taken off here: what it
        took is sale money lost unless it hit the duplicate payment itself
        (:meth:`excess_held`). With *before*, as it stood at that cut."""
        rows = PaymentTransaction.objects.filter(order=order)
        if before is not None:
            rows = rows.filter(before.earlier())
        return (
            rows_total(rows.filter(kind__in=RECEIPT_KINDS))
            - rows.filter(
                kind__in=(
                    PaymentTransactionKind.REFUND,
                    PaymentTransactionKind.REFUND_REVERSAL,
                )
            ).aggregate(total=taken_out())["total"]
        )

    @classmethod
    def sync_overcharge(cls, order: Order, trigger: PaymentTransaction) -> None:
        """Keep ``Order.overcharged_at`` equal to the ledger: set while
        :meth:`held` exceeds what the order is STILL for by more than
        rounding (:meth:`overcharge_held`), cleared when refunds or a
        chargeback bring it back.
        What the order is for is :meth:`_still_for`. It is not
        ``amount_due``: that column is a copy written at creation, and an
        order from the previous release can carry its default 0. The
        figure cannot move after placement: the admin and the API have no
        way to edit the lines or the amounts that feed it.

        Called from :meth:`_record` for every new row, under the caller's
        order lock, so the sums and the stamp are one step. The ops email
        goes out once, on the change from clear to set: a row the provider
        redelivers is not new and never reaches here, and a figure that is
        still over after another row changes nothing. An order that closed
        unpaid is flagged and not alerted here: whoever books money on it
        says so itself, for each payment (``payment_after_cancel_recorded``).
        Nothing is refunded here: which payment to give
        back is a person's call. *trigger* is the row that made the change,
        named in the alert.

        The flag, and when the order closed and its sale was put back
        (``had_closed_unpaid``), are read again here: the caller
        holds the order's lock, but may have loaded *order* before it, and
        another payment or refund moved them since.
        """
        order.refresh_from_db(
            fields=["overcharged_at", "closed_unpaid_at", "sale_restored_at"]
        )
        excess = cls.overcharge_held(order)
        over = excess > 0
        if over == (order.overcharged_at is not None):
            return
        order.overcharged_at = timezone.now() if over else None
        order.save(update_fields=["overcharged_at"])
        if over and not had_closed_unpaid(order):
            cls._alert_overcharge(
                order, trigger, Money(excess, order.amount_due.currency)
            )

    @classmethod
    def excess_held(cls, order: Order, *, before: Cut | None = None) -> Decimal:
        """What the ledger holds above what the order is STILL for, to the
        cent: the duplicate-payment excess a refund pays back first
        (:meth:`refundable_excess` reads it). The receipt holds none of it, so
        a cent left out here would be asked of the receipt, which refuses the
        refund. A
        refund of goods lowers what the ledger holds and what the order is
        still for alike (:meth:`_still_for`), without making what is
        left a duplicate. A chargeback takes sale money first, so the excess
        is the same whether the dispute is undecided, kept or returned and
        does not depend on when staff decide. The limit is money: the excess
        is at most what the provider still holds (captures less refunds and
        less every dispute). What a dispute took above the sale
        (:meth:`excess_of_dispute`) is past that limit when it is decided, and
        is left out for good: a refund that fails later does not bring it
        back. A loss an earlier source was already shown with is back in the
        limit (:meth:`_goods_left`), or money that came after it would be a
        second loss once it is paid back. With *before*, the figure as it stood at that cut, every input
        read there (:meth:`held`, and :meth:`goods_returned`, which ignores
        reversals booked at or after it)."""
        held = cls.held(order, before=before)
        disputes = cls._decided_by(before)
        above = cls._above_the_sale(order, held, before, disputes)
        # A money fact, not a rule: no refund can pay back more than the
        # provider still holds (what lost disputes took is gone).
        left = (
            held
            - cls._charged_back_before(order, before)
            + max(-cls._goods_left(order, before, disputes), ZERO)
        )
        return max(min(above, left), ZERO)

    @staticmethod
    def _decided_by(before: Cut | None) -> Q:
        """The disputes staff had decided by the cut *before*, as a filter on
        ``ChargebackDecision``."""
        return Q() if before is None else Q(decided_at__lt=before.moment)

    @classmethod
    def _above_the_sale(
        cls, order: Order, held: Decimal, before: Cut | None, disputes: Q
    ) -> Decimal:
        """Of what was *held* at the cut *before*, the part above what the
        order was still for, less what the *disputes* had taken of it
        (:meth:`_disputed`)."""
        return (
            held
            - cls._still_for(order, before=before)
            - cls._disputed(order, before, disputes)[1]
        )

    @classmethod
    def _goods_left(
        cls, order: Order, before: Cut | None, disputes: Q
    ) -> Decimal:
        """What *order* was still for at the cut *before* once the goods of
        the *disputes* are off it too. Below zero is what was paid out beyond
        everything received: the store's loss, shown already with the sources
        that took it (``CreditAllocation.uncovered``)."""
        return (
            cls._still_for(order, before=before)
            - cls._disputed(order, before, disputes)[0]
        )

    @classmethod
    def sale_left(
        cls,
        order: Order,
        *,
        before: Cut | None = None,
        decision: ChargebackDecision | None = None,
        exclude: Collection[int] = (),
    ) -> Decimal:
        """How much of the sale a source judged at the cut *before* (or the
        dispute of *decision*) can still give back. A source gives back money
        above the sale, then goods up to this; what it took beyond both is the
        store's loss, whatever room the receipt has. The goods of the claims
        made by then that have settled since are off it (:meth:`_claims_at`,
        *exclude* as there); those still PENDING hold their room on the
        receipt, and the source waits for them there."""
        if decision is not None:
            before, disputes = cls._place_of(decision)
        else:
            disputes = cls._decided_by(before)
        settled = cls._claims_at(
            order, before, exclude=exclude, claims_hold=False
        )
        claimed = CreditAllocation.objects.filter(
            refund_attempt__in=settled
        ).aggregate(
            total=Coalesce(Sum("goods_claimed"), ZERO, output_field=AMOUNT)
        )["total"]
        return max(cls._goods_left(order, before, disputes) - claimed, ZERO)

    @staticmethod
    def _place_of(decision: ChargebackDecision) -> tuple[Cut, Q]:
        """The cut a dispute is judged at, and the disputes before it."""
        return Cut(decision.decided_at), Cut.at(decision.chargeback).earlier(
            "chargeback__"
        )

    @staticmethod
    def _closed_by(order: Order, before: Cut | None) -> datetime | None:
        """When *order* had closed unpaid, if it had by the cut *before*: it
        is for nothing from then on, and its close credits what the receipt
        still held."""
        moment = None if before is None else before.moment
        return (
            order.closed_unpaid_at if had_closed_unpaid(order, moment) else None
        )

    @classmethod
    def _still_for(
        cls,
        order: Order,
        *,
        before: Cut | None = None,
    ) -> Decimal:
        """What *order* is still for, now or as it stood at the cut
        *before*: ``calculate_order_total_amount()``, the one
        figure every payment path charges and compares a capture with (lines
        and extras, less promotion, loyalty and gift card), or nothing from
        the moment it closed unpaid; less the goods its refunds returned
        (since the close, for one that closed: the close took the earlier ones
        into account). Below zero, refunds paid out more than there was."""
        closed_at = cls._closed_by(order, before)
        price = (
            ZERO
            if closed_at is not None
            else order.calculate_order_total_amount().amount
        )
        return price - cls.goods_returned(order, before=before, since=closed_at)

    @staticmethod
    def goods_returned(
        order: Order,
        *,
        before: Cut | None = None,
        since: datetime | None = None,
    ) -> Decimal:
        """The goods the provider's money has paid back, as it stood at a cut:
        what every refund that moved before *before* (``None``:
        every one that moved) returned of goods (``goods_claimed``: what it
        owed after the duplicate payment), less what the provider reported
        failed of it by the same cut. A reversal booked at or after the cut is
        not yet known there, however late the refund is decided. Gift card and
        points returns are not the provider's money; a chargeback is no part of
        it (:meth:`excess_held` takes off only what a lost dispute
        took of the duplicate payment itself: a dispute on the sale is sale
        money lost, whichever way staff decide its goods). A refund's
        duplicate-payment part owes no credit and is no goods: the order is
        still for what the ledger holds less this, so the excess is what is
        above it (:meth:`excess_held`). With *since*, only of the refunds
        judged from that moment on: a claim when it was made, any other at its
        own row."""
        rows = (
            CreditAllocation.objects.filter(
                order=order,
                moved_at__isnull=False,
                goods_claimed__gt=0,
                decision__isnull=True,
            )
            .exclude(refund_attempt__kind=RefundAttemptKind.STORED_VALUE)
            .select_related("refund", "refund_attempt__refund")
        )
        if before is not None:
            rows = rows.filter(moved_at__lt=before.moment)
        if since is not None:
            rows = rows.filter(
                Q(refund__created_at__gte=since)
                | Q(refund_attempt__created_at__gte=since)
            )
        sources = [
            (row, row.refund or row.refund_attempt.refund) for row in rows
        ]
        if not sources:
            return ZERO
        reversals = PaymentTransaction.objects.filter(
            kind=PaymentTransactionKind.REFUND_REVERSAL,
            provider_reference__in={
                refund.provider_reference for _row, refund in sources if refund
            },
        )
        if before is not None:
            reversals = reversals.filter(before.earlier())
        failed: dict[tuple[str, str], Decimal] = {}
        for reversal in reversals:
            key = (reversal.provider, reversal.provider_reference)
            failed[key] = failed.get(key, ZERO) + Decimal(
                reversal.amount.amount
            )
        total = ZERO
        for row, refund in sources:
            paid = Decimal((refund or row.refund_attempt).amount.amount)
            if refund:
                paid -= failed.get(
                    (refund.provider, refund.provider_reference), ZERO
                )
            total += max(min(row.goods_claimed, paid), ZERO)
        return total

    @staticmethod
    def _charged_back_before(order: Order, before: Cut | None) -> Decimal:
        """What lost disputes had taken from *order*'s payments by the cut
        *before* (``None``: all of it)."""
        rows = PaymentTransaction.objects.filter(
            order=order, kind=PaymentTransactionKind.CHARGEBACK
        )
        if before is not None:
            rows = rows.filter(before.earlier())
        return rows_total(rows)

    @classmethod
    def _disputed(
        cls, order: Order, before: Cut | None, disputes: Q
    ) -> tuple[Decimal, Decimal]:
        """What the *disputes* (a filter on ``ChargebackDecision``) whose
        goods came back took: their goods (``goods_claimed``, fixed when each
        was decided), and the rest of their money. One with no allocation yet
        is all goods. One decided before the order closed unpaid has none
        after it: the close took them into account."""
        closed_at = cls._closed_by(order, before)
        goods = rest = ZERO
        for amount, claimed, decided_at in (
            ChargebackDecision.objects.filter(
                disputes, chargeback__order=order, goods_returned=True
            )
            .annotate(goods=Sum("allocations__goods_claimed"))
            .values_list("chargeback__amount", "goods", "decided_at")
        ):
            part = amount if claimed is None else claimed
            if closed_at is not None and decided_at < closed_at:
                part = ZERO
            goods += part
            rest += amount - part
        return goods, rest

    @classmethod
    def excess_of_dispute(
        cls,
        order: Order,
        decision: ChargebackDecision,
        *,
        exclude: Collection[int] = (),
        claims_hold: bool = True,
    ) -> Decimal:
        """The part of a lost dispute, on the decision that its goods came
        back, that took money held above the sale and not the sale's: like the
        excess a refund pays back (:meth:`refundable_excess`), it owes no
        credit.

        A refund takes the excess first and a dispute last. With two payments
        and one of them disputed, the goods are the dispute's, and the other
        payment is still refundable as the duplicate it is. So this is the
        excess there was, less what of it could still be paid back once the
        dispute had taken its money: a cent captured over the price, when the
        dispute took the whole payment.

        It is judged at the decision, the disputes before it and the refund
        claims made by then taken off, by how each claim stands
        (:meth:`_claims_at`, *exclude* and *claims_hold* as there). The caller
        holds the order lock."""
        amount = Decimal(decision.chargeback.amount.amount)
        before, disputes = cls._place_of(decision)
        claims = cls._claims_at(
            order, before, exclude=exclude, claims_hold=claims_hold
        )
        held = cls.held(order, before=before)
        above = cls._above_the_sale(
            order, held, before, disputes
        ) - cls._duplicate_part(claims)
        left = (
            held
            - cls._charged_back_before(order, Cut.at(decision.chargeback))
            - amount
            - rows_total(claims)
        )
        return min(max(max(above, ZERO) - max(left, ZERO), ZERO), amount)

    @classmethod
    def overcharge_held(cls, order: Order) -> Decimal:
        """What the customer paid above what the order is for, in money: the
        operational figure behind ``Order.overcharged_at`` ("refund this").
        Unlike :meth:`excess_held`, which says what a refund owes no credit
        for, it counts what lost disputes took back (the card network
        already returned that money) and the goods of a chargeback staff
        decided came back (they lower what the order is for), and it is zero
        while it is no more than the rounding tolerance: a provider may
        capture a cent more than the order costs, which is nothing to alert.
        An order that closed unpaid costs nothing, so there is nothing to
        round against and its last cent is owed back too. A loss is not owed
        back: money that comes after one makes it good first."""
        excess = (
            cls.held(order)
            - PaymentLedger.charged_back(order)
            - max(cls._goods_left(order, None, Q()), ZERO)
        )
        tolerance = (
            ZERO if had_closed_unpaid(order) else PAYMENT_AMOUNT_TOLERANCE
        )
        return excess if excess > tolerance else ZERO

    @staticmethod
    def _claims_at(
        order: Order,
        before: Cut | None,
        *,
        exclude: Collection[int],
        claims_hold: bool,
    ) -> QuerySet[RefundAttempt]:
        """The provider claims (other than *exclude*) that count at the cut
        *before* although the ledger up to it does not hold them, judged by
        when each was MADE, never by when its refund row was written: one
        still PENDING, unless *claims_hold* is false (what there would be if
        each were released without a refund), and one SETTLED whose refund row
        sorts after the cut. A DECLINED one never counts."""
        claims = RefundAttempt.objects.filter(
            order=order, kind=RefundAttemptKind.PROVIDER
        ).exclude(pk__in=exclude)
        counts = (
            Q(status=RefundAttemptStatus.PENDING)
            if claims_hold
            else Q(pk__in=())
        )
        if before is None:
            return claims.filter(counts)
        settled_after = Q(
            Q(refund__created_at__gt=before.moment)
            | Q(refund__created_at=before.moment, refund_id__gte=before.pk),
            status=RefundAttemptStatus.SETTLED,
            refund__isnull=False,
        )
        return claims.filter(
            counts | settled_after, created_at__lt=before.moment
        )

    @staticmethod
    def _duplicate_part(claims: QuerySet[RefundAttempt]) -> Decimal:
        """What *claims* hold of the duplicate payment: each one's amount
        less the goods it claimed (``CreditAllocation.goods_claimed``, fixed
        when it was made, after the excess then). A claim for goods takes
        money out of the ledger and adds the same to the goods returned, so
        it leaves the excess where it was: it is on both sides or neither."""
        return sum(
            (
                max(Decimal(claim.amount.amount) - claim.goods, ZERO)
                for claim in claims.annotate(
                    goods=Coalesce(
                        Sum("allocations__goods_claimed"),
                        ZERO,
                        output_field=AMOUNT,
                    )
                )
            ),
            ZERO,
        )

    @classmethod
    def refundable_excess(
        cls,
        order: Order,
        *,
        before: Cut | None = None,
        exclude: Collection[int] = (),
        claims_hold: bool = True,
    ) -> Decimal:
        """The part of a refund that gives back a duplicate payment and not
        the sale: a refund pays the excess back first, so it owes no credit
        document and takes no room on the receipt.

        It is the excess as it stood at the refund's own moment: the ledger
        up to that row (*before*, ``None`` for a refund being claimed now),
        which already holds what every earlier refund took of it, less the
        provider claims (other than *exclude*) made before that moment, by
        how each stands (:meth:`_claims_at`):

        * PENDING: its money is spoken for (released, and so not held, with
          ``claims_hold=False``: what the excess would be if every PENDING
          claim were released without a refund, which
          ``credit_allocation.allocation.allocate_source`` compares to leave a source
          undecided);
        * SETTLED: its refund took that much of the excess, and it holds it
          in both modes. When its refund row sorts after *before* the ledger
          up to *before* does not hold it, so it is counted here; when the
          row sorts before, the ledger already does;
        * DECLINED: nothing.

        Later money never changes it, so the same refund gets the same
        excess whenever it is allocated. The caller holds the order lock."""
        claims = cls._claims_at(
            order, before, exclude=exclude, claims_hold=claims_hold
        )
        return max(
            cls.excess_held(order, before=before) - cls._duplicate_part(claims),
            ZERO,
        )

    @staticmethod
    def _alert_overcharge(
        order: Order, trigger: PaymentTransaction, excess: Money
    ) -> None:
        """Tell staff the customer paid more than the order is for: an
        ERROR log (the monitored channel), a note on the order, and the ops
        email."""

        logger.error(
            "Order %s is overcharged by %s: payment %s (%s) brought what "
            "the ledger holds above what the order is for — refund the "
            "excess; nothing was refunded automatically",
            order.pk,
            excess,
            trigger.provider_reference,
            trigger.provider,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"Payment {trigger.provider_reference} ({trigger.provider}) "
                f"means the customer paid {excess} more than the order is "
                "for. Refund the excess."
            ),
        )
        try:
            email_send.send_email(
                "ops.overcharged",
                Overcharged(
                    order_id=order.pk,
                    payment_id=trigger.provider_reference,
                    provider=trigger.provider,
                    excess=excess,
                ),
            )
        except Exception:
            logger.exception(
                "Could not send the overcharge alert for order %s", order.pk
            )
