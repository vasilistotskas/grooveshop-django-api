"""Where a claimed refund sits on the receipt's VAT rates.

Part of the claim (``order.refunds.claim``): it runs in the claim's
transaction, under the order lock, and refuses what the receipt cannot hold
before any provider is asked.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from django.utils.translation import gettext_lazy as _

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
from order.payments.overcharge import Overcharge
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
    def _allocate_claim(
        order: Order,
        attempts: Sequence[RefundAttempt],
        pieces: Sequence[credit_pieces.Piece] = (),
    ) -> None:
        """Fix, now and under the order lock, where the refund sits on the
        receipt's VAT rates: its amount spread over the headroom left at
        this moment (``order.accounting.credit_allocation``), laid over its shares in
        order. A refund the headroom cannot hold is refused before any
        provider is called: its credit document could never be issued.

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
        provider_amount = sum(
            (
                a.amount.amount
                for a in attempts
                if a.kind == RefundAttemptKind.PROVIDER
            ),
            Decimal(0),
        )
        share = Overcharge.share(order, provider_amount, exclude=ids)
        if share != Overcharge.share(
            order, provider_amount, exclude=ids, claims_hold=False
        ):
            # What this refund owes depends on whether a claim still PENDING
            # is settled or declined, which nobody knows yet. Decide nothing
            # on a guess: wait, as a refund booked without a claim does.
            raise RefundClaimAllocation._waiting_error(
                order,
                credit_blockers.share_holders(
                    order, provider_amount, exclude=ids
                ),
            )
        # Each provider share takes what is left of the excess, then of the
        # goods; the rest is the loss of the store, which asks for no credit.
        excess, goods = share.excess, share.goods
        lost = [Decimal(0)] * len(attempts)
        for i, attempt in enumerate(attempts):
            if attempt.kind != RefundAttemptKind.PROVIDER:
                continue
            taken = min(excess, owed[i])
            excess -= taken
            credited = min(goods, owed[i] - taken)
            goods -= credited
            lost[i] = owed[i] - taken - credited
            owed[i] = credited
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
        for attempt, share_pieces, loss in zip(
            attempts, per_share, lost, strict=True
        ):
            credit_records.store(
                order,
                share_pieces,
                nothing_owed=not share_pieces,
                uncovered=loss,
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
        the headroom cannot hold is."""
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
