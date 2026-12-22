"""A refund's pieces: each part of its money at one VAT rate, and the pure
arithmetic over them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from order.checkout.discounts import proportional_shares
from order.payments.ledger_sums import ZERO


@dataclass(frozen=True)
class Piece:
    """A part of a refund that belongs to one VAT rate (gross)."""

    kind: str
    rate: Decimal
    amount: Decimal
    item_pk: int | None = None
    quantity: int = 0
    #: Of a refund by lines, the part of the line's value that went back as
    #: loyalty points: no room and no credit, but value the line has had
    #: back. ``amount`` is the part that is room.
    points: Decimal = ZERO
    #: Of a refund by lines, what the whole request claimed for the line and
    #: what its units lean on besides (``CreditAllocation.line_claimed``,
    #: ``line_carried``). Facts of the request, like ``quantity``: the same on
    #: every part a piece is cut into.
    line_claimed: Decimal = ZERO
    line_carried: Decimal = ZERO


def pieces_of(allocation: Mapping[Decimal, Decimal]) -> list[Piece]:
    return [
        Piece(kind="", rate=rate, amount=amount)
        for rate, amount in sorted(allocation.items(), reverse=True)
    ]


def split_over_shares(
    pieces: Sequence[Piece], shares: Sequence[Decimal]
) -> list[list[Piece]]:
    """Lay *pieces* over *shares* in order (they total the same); a piece
    cut at the end of a share becomes two parts of the same rate and line,
    each with its own value and everything else the piece says."""
    remaining = list(pieces)
    out: list[list[Piece]] = []
    for share in shares:
        take: list[Piece] = []
        left = share
        while left > 0 and remaining:
            piece = remaining[0]
            if piece.amount <= left:
                take.append(piece)
                left -= piece.amount
                remaining.pop(0)
                continue
            take.append(replace(piece, amount=left))
            remaining[0] = replace(piece, amount=piece.amount - left)
            left = ZERO
        out.append(take)
    return out


def scale_pieces(pieces: Sequence[Piece], total: Decimal) -> list[Piece]:
    """*pieces* cut down to *total* of room in proportion, to the cent, each
    keeping its line, kind and rate. What is cut off is not lost: it becomes
    the piece's ``points``, value the line has had back that owes no credit
    (a piece left with no room at all stays, as points only). A *total* that
    is not less than their sum leaves them as they are."""
    held = sum((p.amount for p in pieces), ZERO)
    if total >= held:
        return list(pieces)
    shares = (
        proportional_shares(
            max(total, ZERO),
            {i: piece.amount for i, piece in enumerate(pieces)},
        )
        if total > 0
        else {i: ZERO for i in range(len(pieces))}
    )
    return [
        replace(
            piece,
            amount=shares[i],
            points=piece.points + piece.amount - shares[i],
        )
        for i, piece in enumerate(pieces)
    ]


def by_rate(pieces: Iterable[Piece]) -> dict[Decimal, Decimal]:
    """The gross of *pieces* per VAT rate."""
    out: dict[Decimal, Decimal] = {}
    for piece in pieces:
        out[piece.rate] = out.get(piece.rate, ZERO) + piece.amount
    return out
