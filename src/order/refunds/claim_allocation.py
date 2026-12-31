"""Where a claimed refund sits on the receipt's VAT rates.

Part of the claim (``order.refunds.claim``): it runs in the claim's
transaction, under the order lock, and refuses what the receipt cannot hold
before any provider is asked.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from decimal import Decimal

from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from order.accounting.credit_allocation import blockers as credit_blockers
from order.accounting.credit_allocation import pieces as credit_pieces
from order.accounting.credit_allocation import records as credit_records
from order.accounting.credit_allocation import room as credit_room
from order.closed_unpaid import had_closed_unpaid
from order.exceptions import (
    PaymentError,
)
from order.models.order import (
    Order,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
)
from order.payments.overcharge import Overcharge, Share
from order.payments.stored_value import StoredValues


class RefundClaimAllocation:
    @staticmethod
    def _waiting_error(
        order: Order, claims: Sequence[RefundAttempt] | None = None
    ) -> PaymentError:
        """The refusal of a refund that must wait for claims still PENDING
        (*claims*, or those that keep a source of the order undecided)."""
        return PaymentError(
            _(
                "Another refund of this order is waiting for "
                "%(blockers)s to be settled, so nothing more can be "
                "refunded until then."
            )
            % {"blockers": credit_blockers.describe_blockers(order, claims)}
        )

    @staticmethod
    def _share_without_loss(
        order: Order, attempts: Sequence[RefundAttempt], *, by_lines: bool
    ) -> Share:
        """How the provider's part of the refund divides
        (``Overcharge.share``), refused when some of it would be the store's
        loss: money the customer has back already, or more than the order's
        payments still hold together (``Overcharge.money_left``), whatever this
        one payment holds. A loss is only ever recorded of money that has gone;
        this refund has not been asked of the provider yet.

        It waits, and is never refused, while a claim still PENDING decides
        that, or for a bare amount anything of the share. A refund *by_lines*
        is goods whatever pays for it, so only its loss matters."""
        ids = [a.pk for a in attempts]
        amount = sum(
            (
                a.amount.amount
                for a in attempts
                if a.kind == RefundAttemptKind.PROVIDER
            ),
            Decimal(0),
        )
        share, payable = RefundClaimAllocation._payable(order, amount, ids)
        released, payable_if_claims_fail = RefundClaimAllocation._payable(
            order, amount, ids, claims_hold=False
        )
        if payable != payable_if_claims_fail or (
            not by_lines and share != released
        ):
            # Nobody knows yet whether that claim is settled or declined.
            # Decide nothing on a guess: wait, as a refund booked without a
            # claim does.
            raise RefundClaimAllocation._waiting_error(
                order,
                credit_blockers.share_holders(order, amount, exclude=ids),
            )
        if payable < amount:
            currency = order.amount_due.currency
            raise PaymentError(
                _(
                    "The rest of what was paid for this order has gone back "
                    "already, so a refund of %(amount)s would pay out more "
                    "than came in, and nothing was refunded. Up to "
                    "%(refundable)s can still be refunded."
                )
                % {
                    "amount": Money(amount, currency),
                    "refundable": Money(payable, currency),
                }
            )
        return share

    @staticmethod
    def _payable(
        order: Order,
        amount: Decimal,
        exclude: Collection[int],
        *,
        claims_hold: bool = True,
    ) -> tuple[Share, Decimal]:
        """How *amount* divides, and how much of it is no loss."""
        share = Overcharge.share(
            order, amount, exclude=exclude, claims_hold=claims_hold
        )
        left = Overcharge.money_left(
            order, exclude=exclude, claims_hold=claims_hold
        )
        return share, min(share.excess + share.goods, left)

    @staticmethod
    def _allocate_claim(
        order: Order,
        attempts: Sequence[RefundAttempt],
        pieces: Sequence[credit_pieces.Piece] = (),
    ) -> None:
        """Fix, now and under the order lock, where the refund sits on the
        receipt's VAT rates: its amount spread over the headroom left at
        this moment (``order.accounting.credit_allocation``), laid over its shares in
        order. A refund the headroom cannot hold is refused before any
        provider is called: its credit document could never be issued. So is
        one that would be a loss (:meth:`_share_without_loss`).

        A refund by lines (*pieces*) writes its own pieces instead
        (:meth:`_allocate_lines_claim`)."""
        if pieces:
            RefundClaimAllocation._allocate_lines_claim(order, attempts, pieces)
            return
        if not credit_room.has_rates(order):
            # Nothing taxable: nothing is owed, and each claim is marked
            # allocated so the backfill never picks it up.
            for attempt in attempts:
                credit_records.store(
                    order, [], nothing_owed=True, refund_attempt=attempt
                )
            return
        # Points are a discount, not money returned: their share owes no
        # credit document and takes no room on the receipt. A gift card is
        # payment the receipt holds, until the order closes unpaid: the close
        # credits the whole receipt.
        stored = StoredValues.stored_value(order)
        closed = had_closed_unpaid(order)
        owed = [
            a.amount.amount
            if a.kind == RefundAttemptKind.PROVIDER
            else Decimal(0)
            if closed
            else StoredValues.split_stored_value(stored, a.amount.amount)[0]
            for a in attempts
        ]
        # A duplicate payment is paid back first, and giving it back is not
        # reversing the sale: that part owes no credit and takes no room.
        ids = [a.pk for a in attempts]
        excess = RefundClaimAllocation._share_without_loss(
            order, attempts, by_lines=False
        ).excess
        for i, attempt in enumerate(attempts):
            if attempt.kind != RefundAttemptKind.PROVIDER or excess <= 0:
                continue
            taken = min(excess, owed[i])
            owed[i] -= taken
            excess -= taken
        total = sum(owed, Decimal(0))
        allocation = (
            credit_room.allocate_pro_rata(order, total) if total > 0 else {}
        )
        held = sum(allocation.values(), Decimal(0))
        if held < total:
            if blockers := credit_blockers.room_blockers(
                order,
                lambda **held_by: (
                    sum(
                        credit_room.allocate_pro_rata(
                            order, total, **held_by
                        ).values(),
                        Decimal(0),
                    )
                    < total
                ),
                exclude=ids,
            ):
                raise RefundClaimAllocation._waiting_error(order, blockers)
            raise PaymentError(
                _(
                    "The receipt of this order holds only %(left)s more "
                    "across its VAT rates, less than the %(amount)s to "
                    "refund, so its credit document could not be issued "
                    "and nothing was refunded."
                )
                % {"left": held, "amount": total}
            )
        per_share = credit_pieces.split_over_shares(
            credit_pieces.pieces_of(allocation), owed
        )
        for attempt, share_pieces in zip(attempts, per_share, strict=True):
            credit_records.store(
                order,
                share_pieces,
                nothing_owed=not share_pieces,
                refund_attempt=attempt,
            )

    @staticmethod
    def _allocate_lines_claim(
        order: Order,
        attempts: Sequence[RefundAttempt],
        pieces: Sequence[credit_pieces.Piece],
    ) -> None:
        """Store a refund by lines as what it is: the lines' own pieces
        (order line, kind, VAT rate, units, exact gross from the frozen
        figures), laid over its shares in order (``split_over_shares``), so
        its credit document carries exactly their rates and what a line has
        had back is read from these rows (``order.refunds.refund_lines``).

        The lines are goods the customer returned, owed as credit at their
        own rates in full, so a duplicate payment (``refundable_excess``) is
        never taken out of them: the share is all goods
        (``goods_claimed`` equals its amount) and the duplicate payment
        stays refundable as a bare amount. Points are a discount and owe no
        credit: a stored-value share keeps only the gift card part of its
        pieces, in proportion.

        Each rate must fit its headroom now: a rate the receipt no longer
        holds is refused before any provider is called, as a bare amount
        the headroom cannot hold is. So are lines whose money would be a loss,
        whatever room the receipt has (:meth:`_share_without_loss`)."""
        RefundClaimAllocation._share_without_loss(
            order, attempts, by_lines=True
        )
        stored = StoredValues.stored_value(order)
        per_share = credit_pieces.split_over_shares(
            pieces, [a.amount.amount for a in attempts]
        )
        kept = [
            credit_pieces.scale_pieces(
                share_pieces,
                StoredValues.split_stored_value(stored, a.amount.amount)[0],
            )
            if a.kind == RefundAttemptKind.STORED_VALUE
            else share_pieces
            for a, share_pieces in zip(attempts, per_share, strict=True)
        ]
        wanted = credit_pieces.by_rate(
            piece for share_pieces in kept for piece in share_pieces
        )
        short = credit_room.first_short_rate(order, wanted)
        if short is not None:
            # A claim still PENDING may hold the room: the refusal is then
            # "wait", never the final "the receipt holds only".
            if blockers := credit_blockers.room_blockers(
                order,
                lambda **held: (
                    credit_room.first_short_rate(order, wanted, **held)
                    is not None
                ),
                exclude=[a.pk for a in attempts],
            ):
                raise RefundClaimAllocation._waiting_error(order, blockers)
            rate, left = short
            raise PaymentError(
                _(
                    "The receipt of this order holds only %(left)s more at "
                    "%(rate)s%% VAT, less than these lines are worth "
                    "(%(amount)s), so their credit document could not be "
                    "issued and nothing was refunded. A goodwill refund of "
                    "an amount can still be made."
                )
                % {"left": left, "rate": rate, "amount": wanted[rate]}
            )
        for attempt, share_pieces in zip(attempts, kept, strict=True):
            credit_records.store(
                order,
                share_pieces,
                nothing_owed=not share_pieces,
                refund_attempt=attempt,
            )
