"""What an order's books should hold, replayed from its ledger in time order
from the product rules, never through the code's formulas.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import (
    ChargebackDecision,
    Order,
    PaymentTransaction,
    RetailCredit,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.models.retail_credit import CreditReason
from tests.integration.order.credit_allocation.support import ZERO


@dataclass
class Source:
    """One thing that returned goods: a refund (claimed or not), gift card
    value paid back, or a chargeback whose goods came back."""

    goods: Decimal
    #: ``pre``: its money moved before the receipt (the receipt is net of
    #: it); ``post``: it owes the receipt a credit; ``open``: a claim made
    #: before the receipt whose money has not moved yet.
    when: str
    covered: Decimal = ZERO
    uncovered: Decimal = ZERO
    allocated: bool = False
    #: Allocated before any receipt, against the order's own lines.
    pre_allocated: bool = False
    #: A credit was issued before a reversal: it stands whatever follows.
    frozen: bool = False


@dataclass
class Replay:
    #: What the receipt should be issued for (``None``: no receipt).
    receipt: Decimal | None
    #: Credits that should stand, per the receipt's room.
    credited: Decimal
    #: Money beyond what the receipt had room to credit.
    uncovered: Decimal
    #: Goods netted from the receipt and reversed after it.
    understated: Decimal
    #: What the store kept, before any receipt, of what was paid for the sale.
    kept: Decimal


class Oracle:
    """What the order's ledger says was goods, replayed in time order and
    independent of how the platform stores it (``docs/order/index.md`` §7).

    The rules, from first principles:

    * a refund pays back first the duplicate-payment EXCESS as it stood at
      its moment: what is held (captures less refunds, net of the reversals
      booked before it) above what the order is still for (its total less
      the goods already returned), less what an older claim in flight holds;
    * a claim is judged when it was made; a refund nobody claimed at its own
      row; a reversal booked later changes no earlier judgement, and comes
      off the duplicate part of the refund first;
    * a lost dispute (chargeback) takes money of the sale first: a goods-kept
      one never reduces what the order is still for and never eats the
      duplicate payment (owner rule), and a goods-returned one takes as much
      from what is held as it takes from what the order is for, so it nets
      to zero. A chargeback whose decision is open, or was taken after a
      refund, therefore judges that refund exactly as the decision would
      have if taken at the chargeback's own moment. Its goods are a credit
      source when staff decided they came back, at the decision: at most the
      sale money that was still left to take, after the refunds, the claims in
      flight and the disputes before it. What it took beyond that was never
      the sale's: it is no goods, and no refund can pay it back any more;
    * before any receipt, a source whose money moved is netted from the
      receipt-to-be, capped by the order's own lines (the sale): goods
      claimed beyond what the order sold are ``uncovered``, whether or not a
      receipt is ever issued;
    * there is a receipt exactly when the store kept something of what was
      paid for the sale: a cent the provider never captured is not kept;
    * once everything paid went back, the close credits what the receipt still
      holds: the cent nobody paid (the test's own observation says when);
    * gift card value paid back is goods but not provider money;
    * the receipt is net of the goods that came back before it; what comes
      back after it is credited, up to what the receipt still holds (money
      beyond that is ``uncovered``, a refund that went through anyway);
      goods netted from the receipt and reversed after it leave it
      ``understated``; a reversal of a refund whose credit was issued leaves
      the credit standing (*stands*, from the test's own observation), and
      one before the credit shrinks the credit, the uncovered part first.
    """

    def __init__(self, order: Order, total: Decimal, sale: Decimal):
        self.order = order
        #: What the provider's money paid for (the order's total).
        self.total = total
        #: What the receipt holds before anything is returned.
        self.sale = sale

    def _excess(self, held: Decimal, goods: Decimal, pending: Decimal):
        return max(held - (self.total - goods) - pending, ZERO)

    def replay(
        self,
        receipt_at: datetime | None,
        stands: dict[str, list[bool]] | None = None,
    ) -> Replay:
        """The books as they should be, for a receipt issued at
        *receipt_at*; *stands* says, per refund reference and in order of
        its reversals, whether a credit for it existed at each."""
        stands = {k: list(v) for k, v in (stands or {}).items()}
        order = self.order
        events: list[tuple[datetime, int, int, str, object]] = []
        if receipt_at is not None:
            events.append((receipt_at, -1, 0, "receipt", None))
        for row in PaymentTransaction.objects.filter(order=order):
            events.append((row.created_at, 1, row.pk, "tx", row))
        for att in RefundAttempt.objects.filter(
            order=order, kind=RefundAttemptKind.PROVIDER
        ).exclude(status=RefundAttemptStatus.DECLINED):
            if att.status == RefundAttemptStatus.SETTLED and att.refund is None:
                # Documented (§7): it answered another attempt's refund, and
                # moved no money of its own.
                continue
            events.append((att.created_at, 0, att.pk, "claim", att))
        for dec in ChargebackDecision.objects.filter(
            chargeback__order=order, goods_returned=True
        ).select_related("chargeback"):
            events.append((dec.decided_at, 2, dec.pk, "decision", dec))
        for credit in RetailCredit.objects.filter(
            order=order, reason=CreditReason.SETTLEMENT
        ):
            events.append((credit.created_at, 4, credit.pk, "close", credit))
        for gc in GiftCardTransaction.objects.filter(
            order=order, kind=GiftCardTransactionKind.REFUND_CREDIT
        ):
            events.append((gc.created_at, 3, gc.pk, "gift", gc))
        events.sort(key=lambda e: e[:3])

        claimed_refunds = {
            a.refund_id: a.pk
            for a in RefundAttempt.objects.filter(
                order=order, refund__isnull=False
            )
        }
        held = ZERO
        captured = ZERO
        closed = ZERO
        #: chargeback pk -> what it took of the sale; and what the returned
        #: ones took beyond it, in all
        disputed: dict[int, Decimal] = {}
        disputed_excess = ZERO
        provider_goods = ZERO
        receipt_total: Decimal | None = None
        room = ZERO
        understated = ZERO
        #: claim pk -> (source, the part of its amount that was excess)
        pending: dict[int, tuple[Source, Decimal]] = {}
        #: refund reference -> [source, amount, reversed so far]
        parts: dict[str, list] = {}
        waiting: list[Source] = []
        sources: list[Source] = []
        #: what the order's lines can still take before any receipt
        pre_room = self.sale

        def allocate(src: Source) -> None:
            nonlocal room
            if receipt_total is None:
                waiting.append(src)
                return
            src.covered = min(src.goods, room)
            src.uncovered = src.goods - src.covered
            room -= src.covered
            src.allocated = True

        def new_source(
            goods: Decimal, when: datetime, *, claim: bool = False
        ) -> Source:
            nonlocal pre_room
            after = receipt_at is not None and when > receipt_at
            kind = "post" if after else "open" if claim else "pre"
            src = Source(goods, kind)
            sources.append(src)
            if after:
                allocate(src)
            else:
                # Before any receipt: a claim at the moment it is made, a
                # refund nobody claimed at its own row.
                src.covered = min(goods, pre_room)
                src.uncovered = goods - src.covered
                src.pre_allocated = True
                pre_room -= src.covered
            return src

        def drop_goods(src: Source, amount: Decimal, stood: bool) -> None:
            nonlocal room, understated, pre_room
            if amount <= 0:
                return
            src.goods -= amount
            if src.when == "pre":
                if receipt_total is not None:
                    understated += amount
                elif src.pre_allocated:
                    from_uncovered = min(src.uncovered, amount)
                    src.uncovered -= from_uncovered
                    src.covered -= amount - from_uncovered
                    pre_room += amount - from_uncovered
            elif stood:
                src.frozen = True
            elif src.allocated and not src.frozen:
                from_uncovered = min(src.uncovered, amount)
                src.uncovered -= from_uncovered
                src.covered -= amount - from_uncovered
                room += amount - from_uncovered

        for when, _rank, _pk, kind, obj in events:
            if kind == "receipt":
                pre = sum(
                    (
                        s.covered if s.pre_allocated else s.goods
                        for s in sources
                        if s.when == "pre"
                    ),
                    ZERO,
                )
                receipt_total = self.sale - pre
                room = receipt_total
                for src in waiting:
                    allocate(src)
                waiting.clear()
                # A claim in flight holds its room from the receipt on, and
                # its money moves after it: it owes a credit, not a netting.
                for src in sources:
                    if src.when == "open":
                        src.when = "post"
                        allocate(src)
            elif kind == "claim":
                assert isinstance(obj, RefundAttempt)
                # Judged now, against what other claims hold in flight.
                excess = self._excess(
                    held - disputed_excess,
                    provider_goods,
                    sum((ex for _s, ex in pending.values()), ZERO),
                )
                amount = Decimal(obj.amount.amount)
                # A refund by lines is goods returned: it takes none of a
                # duplicate payment (docs/order/refunds.md, refund by lines).
                excess = ZERO if obj.request_id else min(excess, amount)
                src = new_source(amount - excess, when, claim=True)
                pending[obj.pk] = (src, excess)
            elif kind == "gift":
                assert isinstance(obj, GiftCardTransaction)
                new_source(Decimal(obj.amount), when)
            elif kind == "decision":
                assert isinstance(obj, ChargebackDecision)
                took = Decimal(obj.chargeback.amount.amount)
                sale_left = (
                    self.total
                    - provider_goods
                    - sum((s.goods for s, _ex in pending.values()), ZERO)
                    - sum(
                        (
                            part
                            for pk, part in disputed.items()
                            if pk < obj.chargeback_id
                        ),
                        ZERO,
                    )
                )
                goods = min(took, max(sale_left, ZERO))
                disputed[obj.chargeback_id] = goods
                disputed_excess += took - goods
                new_source(goods, when)
            elif kind == "close":
                assert isinstance(obj, RetailCredit)
                closed += Decimal(obj.total.amount)
                room -= Decimal(obj.total.amount)
            else:
                assert isinstance(obj, PaymentTransaction)
                row = obj
                amount = Decimal(row.amount.amount)
                if row.kind == PaymentTransactionKind.CHARGE:
                    held += amount
                    captured += amount
                elif row.kind == PaymentTransactionKind.CHARGEBACK:
                    disputed[row.pk] = amount
                elif row.kind == PaymentTransactionKind.REFUND:
                    claim_pk = claimed_refunds.get(row.pk)
                    if claim_pk in pending:
                        # Judged and allocated when it was claimed; the row
                        # only books it.
                        src, excess = pending.pop(claim_pk)
                        if src.when == "open":
                            src.when = "pre"  # it moved before the receipt
                    else:
                        excess = self._excess(
                            held - disputed_excess,
                            provider_goods,
                            sum((ex for _s, ex in pending.values()), ZERO),
                        )
                        excess = min(excess, amount)
                        src = new_source(amount - excess, when)
                    parts[row.provider_reference] = [src, amount, ZERO]
                    provider_goods += src.goods
                    held -= amount
                elif row.kind == PaymentTransactionKind.REFUND_REVERSAL:
                    held += amount
                    part = parts.get(row.provider_reference)
                    if part is not None:
                        src, refunded, reversed_so_far = part
                        part[2] = reversed_so_far = reversed_so_far + amount
                        flags = stands.get(row.provider_reference) or [False]
                        stood = flags.pop(0)
                        keep = min(src.goods, refunded - reversed_so_far)
                        freed = src.goods - keep
                        provider_goods -= freed
                        drop_goods(src, freed, stood)

        credited = closed + sum(
            (s.covered for s in sources if s.when == "post"), ZERO
        )
        uncovered = sum(
            (
                s.uncovered
                for s in sources
                if s.when == "post" or s.pre_allocated
            ),
            ZERO,
        )
        paid = captured + Decimal(order.gift_card_amount.amount)
        kept = min(self.sale, paid) - sum(
            (s.covered for s in sources if s.when == "pre"), ZERO
        )
        return Replay(receipt_total, credited, uncovered, understated, kept)
