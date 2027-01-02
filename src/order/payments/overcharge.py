"""The money an order holds above what it is for: how it is found, alerted and
what of it can be paid back.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import datetime
from decimal import Decimal
from typing import NamedTuple

from django.db.models import (
    Max,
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
    Cut,
    rows_total,
    taken_out,
)
from order.payments.payment_ledger import (
    PAYMENT_AMOUNT_TOLERANCE,
    PaymentLedger,
)
lazy from order.emails.ops import Overcharged

logger = logging.getLogger(__name__)


class Share(NamedTuple):
    """What a source of credit gives back, in the order it does: money above
    the sale, then goods up to what the order is still for. What it took
    beyond both was paid out although it never came in: the store's loss."""

    #: Owes nothing: a duplicate payment, or a cent captured over the price.
    excess: Decimal
    #: Asks the receipt for a credit.
    goods: Decimal
    #: ``CreditAllocation.uncovered``.
    loss: Decimal


class Returned(NamedTuple):
    """The goods that refunds or disputes returned (``goods_claimed``)."""

    goods: Decimal
    #: The part of them that is the store's loss (``uncovered``).
    loss: Decimal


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
        What the order is for is :meth:`_goods_left` of what it asked for. It is
        not ``amount_due``: that column is a copy written at creation, and an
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
        still for alike (:meth:`_goods_left`), without making what is
        left a duplicate. A chargeback takes sale money first, so the excess
        is the same whether the dispute is undecided, kept or returned and
        does not depend on when staff decide. The limit is money: the excess
        is at most what the provider still holds (captures less refunds and
        less every dispute). What a dispute took above the sale
        (:meth:`excess_of_dispute`) is past that limit when it is decided, and
        is left out for good: a refund that fails later does not bring it
        back. A loss an earlier source was already shown with is back in the
        limit (:meth:`_goods_left`), or money that came after it would be a
        second loss once it is paid back. Nor is a payment that never paid the
        order above its sale once a dispute took it
        (:meth:`_lost_of_other_money`). With *before*, the figure as it
        stood at that cut, every input read there (:meth:`held`, and
        :meth:`goods_returned`, which ignores reversals booked at or after
        it)."""
        held = cls.held(order, before=before)
        disputes = cls._decided_by(before)
        price = cls._sold_for(order, before)
        above = cls._above_the_sale(
            order, held, price, before, disputes
        ) - cls._lost_of_other_money(order, before, disputes)
        # A money fact, not a rule: no refund can pay back more than the
        # provider still holds (what lost disputes took is gone).
        left = (
            held
            - cls._charged_back_before(order, before)
            + max(-cls._goods_left(order, price, before, disputes), ZERO)
        )
        return max(min(above, left), ZERO)

    @staticmethod
    def _decided_by(before: Cut | None) -> Q:
        """The disputes staff had decided by the cut *before*, as a filter on
        ``ChargebackDecision``."""
        return Q() if before is None else Q(decided_at__lt=before.moment)

    @classmethod
    def _above_the_sale(
        cls,
        order: Order,
        held: Decimal,
        price: Decimal,
        before: Cut | None,
        disputes: Q,
    ) -> Decimal:
        """Of what was *held* at the cut *before*, the part above what the
        order, sold for *price*, was still for, less what the *disputes*
        (:meth:`_disputed`) and the refunds by lines (:meth:`_lines_above`)
        had taken of it."""
        refunded = cls.goods_returned(order, before=before)
        disputed, excess = cls._disputed(order, before, disputes)
        return (
            held
            - (price - refunded.goods)
            - excess
            - cls._lines_above(price, refunded, disputed)
        )

    @classmethod
    def _goods_left(
        cls, order: Order, price: Decimal, before: Cut | None, disputes: Q
    ) -> Decimal:
        """What *order* was still for at the cut *before*: its *price* less the
        goods that refunds and the *disputes* had returned. Below zero is what
        was paid out beyond everything received: the store's loss, shown
        already with the sources that took it
        (``CreditAllocation.uncovered``)."""
        refunded = cls.goods_returned(order, before=before)
        disputed, _excess = cls._disputed(order, before, disputes)
        return (
            price
            - refunded.goods
            - disputed.goods
            + cls._lines_above(price, refunded, disputed)
        )

    @staticmethod
    def _lines_above(
        price: Decimal, refunded: Returned, disputed: Returned
    ) -> Decimal:
        """What refunds by lines paid with money above the sale. Lines are
        goods in full whichever money pays for them, so on an order with a gift
        card they can take a duplicate payment: more goods than the provider's
        money was for, and no loss."""
        return max(
            refunded.goods
            + disputed.goods
            - refunded.loss
            - disputed.loss
            - price,
            ZERO,
        )

    @classmethod
    def _asks(cls, order: Order, before: Cut | None) -> Decimal:
        """What *order* asked of the provider's money, now or at the cut
        *before*: ``calculate_order_total_amount()``, the one figure every
        payment path charges and compares a capture with (lines and extras,
        less promotion, loyalty and gift card), or nothing from the moment it
        closed unpaid."""
        if cls._closed_by(order, before) is not None:
            return ZERO
        return order.calculate_order_total_amount().amount

    @classmethod
    def _sold_for(cls, order: Order, before: Cut | None) -> Decimal:
        """What the provider's money had bought of *order*, now or at the cut
        *before*: what it asked, or nothing while it had never been paid
        (:meth:`PaymentLedger.was_paid`). Money of an order that nobody paid
        bought no goods, so giving it back returns none, and the order is for
        its whole price when it is paid after all."""
        if not PaymentLedger.was_paid(order, before=before):
            return ZERO
        return cls._asks(order, before)

    @classmethod
    def share(
        cls,
        order: Order,
        amount: Decimal,
        *,
        before: Cut | None = None,
        decision: ChargebackDecision | None = None,
        exclude: Collection[int] = (),
        claims_hold: bool = True,
    ) -> Share:
        """How *amount* of the provider's money divides (:class:`Share`): the
        one rule for whatever gives it back. A refund staff make now, one the
        provider reported (judged at the cut *before*) and the lost dispute of
        *decision* all ask here.

        The refund claims made by then count by how each stands
        (:meth:`_claims_at`, *exclude* and *claims_hold* as there): where the
        answers with and without *claims_hold* differ, it rests on a claim
        nobody has an outcome for yet. The caller holds the order lock."""
        if decision is not None:
            excess = cls.excess_of_dispute(
                order, decision, exclude=exclude, claims_hold=claims_hold
            )
            before, disputes = cls._place_of(decision)
        else:
            excess = min(
                cls.refundable_excess(
                    order,
                    before=before,
                    exclude=exclude,
                    claims_hold=claims_hold,
                ),
                amount,
            )
            disputes = cls._decided_by(before)
        claimed = CreditAllocation.objects.filter(
            refund_attempt__in=cls._claims_at(
                order, before, exclude=exclude, claims_hold=claims_hold
            )
        ).aggregate(
            total=Coalesce(Sum("goods_claimed"), ZERO, output_field=AMOUNT)
        )["total"]
        price = cls._sold_for(order, before)
        left = cls._goods_left(order, price, before, disputes) - claimed
        goods = min(amount - excess, max(left, ZERO))
        return Share(excess, goods, amount - excess - goods)

    @classmethod
    def money_left(
        cls,
        order: Order,
        *,
        exclude: Collection[int] = (),
        claims_hold: bool = True,
    ) -> Decimal:
        """What the payments of *order* still hold, all of them together:
        received, less refunds and every lost dispute, whichever way its goods
        were decided, and less the refund claims without an answer
        (:meth:`_claims_at`, *exclude* and *claims_hold* as there). The balance
        of one payment can hide that another was paid back twice."""
        claims = cls._claims_at(
            order, None, exclude=exclude, claims_hold=claims_hold
        )
        return max(
            cls.held(order)
            - cls._charged_back_before(order, None)
            - rows_total(claims),
            ZERO,
        )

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
    def goods_returned(
        cls, order: Order, *, before: Cut | None = None
    ) -> Returned:
        """The goods the provider's money has paid back, as it stood at a cut:
        what every refund that moved before *before* (``None``:
        every one that moved) returned of goods (``goods_claimed``: what it
        owed after the duplicate payment), less what the provider reported
        failed of it by the same cut. A reversal booked at or after the cut is
        not yet known there, however late the refund is decided. Gift card and
        points returns are not the provider's money; a chargeback is no part of
        it (:meth:`_disputed`). A refund's duplicate-payment part owes no
        credit and is no goods.

        Of an order that closed unpaid, only the refunds judged since then (a
        claim when it was made, any other at its own row): the close took the
        earlier ones into account. None whose goods were sold again
        (``CreditAllocation.sold_again_at``)."""
        since = cls._closed_by(order, before)
        rows = (
            CreditAllocation.objects.filter(
                order=order,
                moved_at__isnull=False,
                goods_claimed__gt=0,
                decision__isnull=True,
                sold_again_at__isnull=True,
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
            return Returned(ZERO, ZERO)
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
        goods = loss = ZERO
        for row, refund in sources:
            paid = Decimal((refund or row.refund_attempt).amount.amount)
            if refund:
                paid -= failed.get(
                    (refund.provider, refund.provider_reference), ZERO
                )
            stands = max(min(row.goods_claimed, paid), ZERO)
            goods += stands
            loss += min(row.uncovered, stands)
        return Returned(goods, loss)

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
    ) -> tuple[Returned, Decimal]:
        """What the *disputes* (a filter on ``ChargebackDecision``) whose
        goods came back took: their goods, fixed when each was decided, and the
        money above the sale.
        One with no allocation yet is all goods. One decided before the order
        closed unpaid has none after it: the close took them into account. Nor
        has one whose goods were sold again: what it took was the payment of
        the sale before."""
        closed_at = cls._closed_by(order, before)
        goods = loss = excess = ZERO
        for amount, claimed, uncovered, sold_again_at, decided_at in (
            ChargebackDecision.objects.filter(
                disputes, chargeback__order=order, goods_returned=True
            )
            .annotate(
                goods=Sum("allocations__goods_claimed"),
                loss=Sum("allocations__uncovered"),
                sold_again_at=Max("allocations__sold_again_at"),
            )
            .values_list(
                "chargeback__amount",
                "goods",
                "loss",
                "sold_again_at",
                "decided_at",
            )
        ):
            part = amount if claimed is None else claimed
            lost = uncovered or ZERO
            if sold_again_at is not None or (
                closed_at is not None and decided_at < closed_at
            ):
                part = lost = ZERO
            goods += part
            loss += lost
            excess += amount - part
        return Returned(goods, loss), excess

    @classmethod
    def _lost_of_other_money(
        cls, order: Order, before: Cut | None, disputes: Q
    ) -> Decimal:
        """What disputes lost by the cut *before* took of money that paid for
        nothing of the sale *order* is for, which so lost none of it: while
        nobody had paid the order (:meth:`PaymentLedger.was_paid`), of a
        payment that came after it closed unpaid, or of one before the sale was
        put back for a courier's cash (``Order.sale_restored_at``). Not what the *disputes* whose goods came back took: :meth:`_disputed`
        counts that."""
        decisions = ChargebackDecision.objects.filter(chargeback__order=order)
        lost = PaymentTransaction.objects.filter(
            order=order, kind=PaymentTransactionKind.CHARGEBACK
        ).exclude(decision__in=decisions.filter(disputes, goods_returned=True))
        if before is not None:
            lost = lost.filter(before.earlier())
        if order.closed_unpaid_at is not None:
            of_other_money = lost.filter(
                charge__created_at__gte=order.closed_unpaid_at
            )
        elif order.sale_restored_at is not None:
            of_other_money = lost.filter(
                charge__created_at__lt=order.sale_restored_at
            )
        else:
            of_other_money = lost.none()
        return rows_total(of_other_money) + sum(
            (
                Decimal(row.amount.amount)
                for row in lost.exclude(pk__in=of_other_money)
                if not PaymentLedger.was_paid(order, before=Cut.at(row))
            ),
            ZERO,
        )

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
            order, held, cls._sold_for(order, before), before, disputes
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
        round against and its last cent is owed back too. One that nobody paid
        yet is for what it asks: a payment of another amount waits for the
        store's review, and only what it brought above that is too much. A loss
        is not owed back: money that comes after one makes it good first."""
        excess = (
            cls.held(order)
            - PaymentLedger.charged_back(order)
            - max(
                cls._goods_left(order, cls._asks(order, None), None, Q()), ZERO
            )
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

    @classmethod
    def cash_after_all_went_back(
        cls, order: Order
    ) -> PaymentTransaction | None:
        """The cash a courier collected for *order* once everything that had
        paid for it had gone back, while the order holds some of it above what
        it is for; ``None`` when there is none. The sale is undone by then, and
        a courier takes the cash only as it hands the goods over: no duplicate
        payment, if the customer kept them.

        Not cash that an order nobody had paid was waiting for: that one paid
        it, whatever had gone back before. Nor any after the sale was put back:
        that is done once."""
        if order.overcharged_at is None or order.sale_restored_at is not None:
            return None
        for cash in PaymentTransaction.objects.filter(
            order=order, kind=PaymentTransactionKind.COD_COLLECTION
        ).order_by("created_at", "pk"):
            cut = Cut.at(cash)
            if (
                PaymentLedger.left_on(cash) > 0
                and PaymentTransaction.objects.filter(
                    cut.earlier(), order=order, kind__in=RECEIPT_KINDS
                ).exists()
                and PaymentLedger.was_paid(order, before=cut)
                and cls.held(order, before=cut)
                <= cls._charged_back_before(order, cut)
            ):
                return cash
        return None

    @classmethod
    def _alert_overcharge(
        cls, order: Order, trigger: PaymentTransaction, excess: Money
    ) -> None:
        """Tell staff the customer paid more than the order is for: an
        ERROR log (the monitored channel), a note on the order, and the ops
        email. Cash of :meth:`cash_after_all_went_back` is not called a
        duplicate: the customer may have kept the goods for it, and then a
        step on the order's page puts the sale back
        (``order.lifecycle.kept_goods``)."""
        given_back = (
            Money(
                PaymentLedger.captured(order) - trigger.amount.amount,
                excess.currency,
            )
            if cls.cash_after_all_went_back(order) == trigger
            else None
        )
        logger.error(
            "Order %s is overcharged by %s: payment %s (%s) brought what "
            "the ledger holds above what the order is for — %s; nothing was "
            "refunded automatically",
            order.pk,
            excess,
            trigger.provider_reference,
            trigger.provider,
            "refund the excess"
            if given_back is None
            else "ask the customer before a refund, all they had paid before "
            "had gone back: if they kept the goods, staff put the sale back on "
            "the order's page",
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"Payment {trigger.provider_reference} ({trigger.provider}) "
                f"means the customer paid {excess} more than the order is "
                "for. "
                + (
                    "Refund the excess."
                    if given_back is None
                    else f"All they had paid before ({given_back}) had gone back "
                    "to them. Ask before you refund it: if they kept the goods, "
                    "this cash is what they paid for them. Then press “The "
                    "customer kept the goods” on the order's page, and the sale "
                    "is put back."
                )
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
                    given_back=given_back,
                ),
            )
        except Exception:
            logger.exception(
                "Could not send the overcharge alert for order %s", order.pk
            )
