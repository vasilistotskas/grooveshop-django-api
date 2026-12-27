"""Decide whether a price reduction may be announced, and against what.

Pure: no ORM and no clock. ``product.pricing.service`` loads the spells and
persists the verdict; this module only holds the rule, so it can be tested
against every case in the statute without a database. Days are the store's
(``settings.TIME_ZONE``).

The rule (Omnibus, as transposed in Greece and Cyprus, strictest of both):

* a reduction is announced against the lowest price of the 30 days BEFORE
  it started, fixed at its start (never rolling);
* the announced percentage is computed from that prior price;
* a price counts only while the product was on sale, which is while
  shoppers could buy it: its page was open and it had stock
  (``Product.is_offered``). Nobody was offered the others. The 30 days are
  then 30 days ON SALE, counted back over any time off sale, and the
  reference is the lowest price of all of them, from the start of the first
  of those days: a price that ended that morning counts, whatever the hour
  the reduction starts at;
* a lower price everybody was offered in those days, which the page did not
  show as the product's (an amount off one piece, a code shown to all),
  counts for the reference too, and never makes a reduction of its own;
* a product on sale for less than 30 days in all, or at no moment of the
  30 days before the reduction, announces nothing;
* a reduction starts when shoppers can buy at it, never off sale;
* a further drop inside an uninterrupted reduction keeps the original
  reference, but only within 60 days of the reduction's start, and only
  while the lowest price everybody could buy at has not risen since: an
  offer beside the page's price that ended in between is a fluctuation,
  as a rise of the page's own price is;
* a reduction survives less than 30 days off sale at an unchanged price.
  Meanwhile it is announced only beside the price it was offered at: the
  page of a sold-out product is open, and may show another one;
* any price increase, a lower price after time off sale, or the reduction
  stopping, ends the episode, and the next reduction is new with a new
  reference.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal

from django.utils import timezone

from product.pricing.constants import (
    PROGRESSIVE_REDUCTION_WINDOW,
    REFERENCE_WINDOW,
)

ONE_HUNDRED = Decimal(100)


@dataclass(frozen=True, slots=True)
class PriceSpell:
    """A period the consumer gross unit price was constant, and the
    product on sale (open and in stock) or not all through it.

    ``valid_to`` is ``None`` for the current spell.
    """

    price: Decimal
    valid_from: datetime
    valid_to: datetime | None
    on_sale: bool


@dataclass(frozen=True, slots=True)
class OfferSpell:
    """A period every shopper could buy one piece of the product below the
    price of its page. ``valid_to`` is ``None`` for the current one."""

    price: Decimal
    valid_from: datetime
    valid_to: datetime | None
    #: The last moment it is known that nobody was offered it: it began then
    #: or later, by ``valid_from`` at the latest. ``None`` when nothing says.
    began_after: datetime | None


@dataclass(frozen=True, slots=True)
class ReductionEpisode:
    """A reduction in force, frozen at its start.

    ``prior_price`` is ``None`` when the reduction exists but nothing may
    be announced: the product was not on sale long enough before it, or is
    off sale now at another price than the reduction's.
    """

    started_at: datetime
    prior_price: Decimal | None


def announced_discount_percent(
    prior_price: Decimal | None, current_price: Decimal | None
) -> int | None:
    """Whole percent between the prior and the current price, or ``None``.

    Floored so the announcement never overstates the reduction
    (CJEU C-330/23: the percentage is computed from the prior price).
    """
    if prior_price is None or current_price is None:
        return None
    if prior_price <= 0 or current_price >= prior_price:
        return None
    percent = (prior_price - current_price) * ONE_HUNDRED / prior_price
    return int(percent.to_integral_value(rounding=ROUND_FLOOR))


def evaluate_reduction(
    *,
    spells: Sequence[PriceSpell],
    offers: Sequence[OfferSpell],
    is_reduction: bool,
    episode: ReductionEpisode | None,
    now: datetime,
) -> ReductionEpisode | None:
    """The reduction episode in force at ``now``, or ``None``.

    ``spells`` are the product's whole record, chronological; the last one
    is current and began at or before ``now``. ``offers`` are the lower
    prices everybody was offered meanwhile, chronological: the reference of
    a reduction that starts reads them, and one in force that goes deeper.
    ``is_reduction`` says the
    current price is a markdown or an unconditional promotion. ``episode``
    is the state this function returned last time.

    The caller records a spell with ``valid_from == now`` whenever the
    price changes or the product goes on or off sale, so a reduction that
    starts now is anchored against history that does not yet contain its
    own price.
    """
    if not spells:
        return None
    on_sale = spells[-1].on_sale
    if (
        episode is not None
        and (is_reduction or not on_sale)
        and _chain_holds(episode, spells, offers, now)
    ):
        return _as_announced(episode, spells, offers, is_reduction=is_reduction)
    return _anchor(spells, offers, now) if is_reduction and on_sale else None


def _chain_holds(
    episode: ReductionEpisode,
    spells: Sequence[PriceSpell],
    offers: Sequence[OfferSpell],
    now: datetime,
) -> bool:
    """Whether the reduction shoppers saw begin is still the same one.

    Only the prices they were offered are compared. A price the product had
    off sale changes nothing: the one it returns at decides. The *offers*
    are judged once, as the page's price drops: an unchanged reduction keeps
    its reference whatever ends beside it.
    """
    current = spells[-1]
    if (
        current.on_sale
        and episode.prior_price is not None
        and current.price >= episode.prior_price
    ):
        return False
    seen: PriceSpell | None = None
    off_sale_since: datetime | None = None
    for spell in spells:
        until = spell.valid_to or now
        if spell.valid_to is not None and until <= episode.started_at:
            continue
        if not spell.on_sale:
            off_sale_since = off_sale_since or spell.valid_from
            if until - off_sale_since >= REFERENCE_WINDOW:
                return False
            continue
        if seen is not None and spell.price > seen.price:
            return False
        if seen is not None and spell.price < seen.price:
            since_start = spell.valid_from - episode.started_at
            if off_sale_since or since_start > PROGRESSIVE_REDUCTION_WINDOW:
                return False
            if spell.valid_from == now and _lowest_rose(
                spells, offers, episode.started_at, now
            ):
                return False
        seen, off_sale_since = spell, None
    return True


def _lowest_rose(
    spells: Sequence[PriceSpell],
    offers: Sequence[OfferSpell],
    since: datetime,
    now: datetime,
) -> bool:
    """Whether the lowest price everybody could buy at went up at any moment
    after *since*, *now* included.

    An offer whose price the page takes over (a code made automatic) ends
    without a rise.
    """
    lowest: Decimal | None = None
    for _moment, page, offer in _on_sale_at(spells, offers, since, now):
        if page is None:
            continue
        price = page.price if offer is None else min(page.price, offer.price)
        if lowest is not None and price > lowest:
            return True
        lowest = price
    return False


def _on_sale_at(
    spells: Sequence[PriceSpell],
    offers: Sequence[OfferSpell],
    since: datetime,
    now: datetime,
) -> Iterator[tuple[datetime, PriceSpell | None, OfferSpell | None]]:
    """The price of the page, and the lower one offered beside it, at *since*
    and at each moment after it, up to *now*, that one of them began or ended.
    No page while the product was off sale. One pass over both records."""
    edges = {since} | {
        edge
        for period in (*spells, *offers)
        for edge in (period.valid_from, period.valid_to)
        if edge is not None and since < edge <= now
    }
    page, offer = _Running(spells), _Running(offers)
    for moment in sorted(edges):
        shown = page.at(moment)
        yield (
            moment,
            shown if shown is not None and shown.on_sale else None,
            offer.at(moment),
        )


class _Running[Period: (PriceSpell, OfferSpell)]:
    """Which of *periods*, chronological, runs at moments asked in order."""

    def __init__(self, periods: Sequence[Period]) -> None:
        self._periods = periods
        self._next = 0

    def at(self, moment: datetime) -> Period | None:
        while (
            self._next < len(self._periods)
            and self._periods[self._next].valid_from <= moment
        ):
            self._next += 1
        if self._next == 0:
            return None
        last = self._periods[self._next - 1]
        ended = last.valid_to is not None and last.valid_to <= moment
        return None if ended else last


def prior_price_with_offer(
    *,
    spells: Sequence[PriceSpell],
    offers: Sequence[OfferSpell],
    now: datetime,
) -> Decimal | None:
    """The earlier price that may stand beside the lowest price everybody can
    pay at *now*, which an offer gives, or ``None``.

    The rule is the page's (:func:`evaluate_reduction`), asked of the lowest
    price: the reduction begins as an offer first makes the piece cheaper than
    its page while it is on sale. It begins anew at a rise, at a drop more than
    60 days after its start or across time off sale, and at a return after 30
    days off sale.

    An offer can have begun before its record did. So the 30 days are counted
    from the last moment it is known not to have run
    (``OfferSpell.began_after``), and every price since is one of them: whenever
    it began, the lowest price before it is among them. With no such moment
    nothing is announced.
    """
    if not spells:
        return None
    start: datetime | None = None
    began_after: datetime | None = None
    lowest: Decimal | None = None
    off_sale_since: datetime | None = None
    for moment, page, offer in _on_sale_at(
        spells, offers, spells[0].valid_from, now
    ):
        if page is None:
            off_sale_since = off_sale_since or moment
            continue
        if offer is None:
            start, lowest, off_sale_since = None, page.price, None
            continue
        if (
            start is None
            or lowest is None
            or offer.price > lowest
            or (
                off_sale_since is not None
                and moment - off_sale_since >= REFERENCE_WINDOW
            )
            or (
                offer.price < lowest
                and (
                    off_sale_since is not None
                    or moment - start > PROGRESSIVE_REDUCTION_WINDOW
                )
            )
        ):
            start, began_after = moment, offer.began_after
        lowest, off_sale_since = offer.price, None
    if start is None or lowest is None or began_after is None:
        return None
    before = _offered_before(spells, offers, began_after)
    if before is None:
        return None
    since_then = (
        period.price
        for period in (*(s for s in spells if s.on_sale), *offers)
        if period.valid_from < start
        and (period.valid_to is None or period.valid_to > began_after)
    )
    reference = min((*before, *since_then))
    return reference if lowest < reference else None


def _as_announced(
    episode: ReductionEpisode,
    spells: Sequence[PriceSpell],
    offers: Sequence[OfferSpell],
    *,
    is_reduction: bool,
) -> ReductionEpisode:
    """The episode in force, with the reference that may stand beside the
    price of now. Off sale at another price than shoppers were offered it is
    withheld, and back at that one it is what it was: the record before the
    start does not change."""
    current = spells[-1]
    if not current.on_sale:
        offered = next(
            (spell.price for spell in reversed(spells) if spell.on_sale), None
        )
        if not is_reduction or current.price != offered:
            return ReductionEpisode(episode.started_at, prior_price=None)
    if episode.prior_price is not None:
        return episode
    before = _offered_before(spells, offers, episode.started_at)
    return ReductionEpisode(
        episode.started_at, prior_price=min(before) if before else None
    )


def _anchor(
    spells: Sequence[PriceSpell], offers: Sequence[OfferSpell], start: datetime
) -> ReductionEpisode | None:
    """Begin a new episode at ``start`` and fix its reference."""
    offered = _offered_before(spells, offers, start)
    if offered is None:
        return ReductionEpisode(started_at=start, prior_price=None)
    reference = min(offered)
    if spells[-1].price >= reference:
        # The price is not below anything it was in the reference period:
        # there is no reduction to announce, and a later drop starts
        # afresh instead of inheriting this one.
        return None
    return ReductionEpisode(started_at=start, prior_price=reference)


def _offered_before(
    spells: Sequence[PriceSpell], offers: Sequence[OfferSpell], start: datetime
) -> list[Decimal] | None:
    """The prices of the reference period of a reduction starting at
    ``start``: the shortest one before it that holds 30 days on sale, from
    the start of its first day. The *offers* of that period are among them,
    the one that ended as the reduction started included.

    ``None`` when there is none, or when the product was not on sale at
    any moment of the 30 days before ``start``: a price from before them
    is not "the lowest price of the 30 days before", as every surface
    calls the reference.
    """
    prices: list[Decimal] = []
    on_sale = timedelta(0)
    period_start: datetime | None = None
    for spell in reversed(spells):
        if not spell.on_sale or spell.valid_from >= start:
            continue
        until = min(spell.valid_to or start, start)
        if not prices and until <= start - REFERENCE_WINDOW:
            return None
        if period_start is not None and until <= period_start:
            break
        prices.append(spell.price)
        on_sale += until - spell.valid_from
        if period_start is None and on_sale >= REFERENCE_WINDOW:
            period_start = _day_start(
                spell.valid_from + (on_sale - REFERENCE_WINDOW)
            )
    if period_start is None:
        return None
    prices.extend(
        offer.price
        for offer in offers
        if offer.valid_from < start
        and (offer.valid_to is None or offer.valid_to > period_start)
    )
    return prices


def _day_start(moment: datetime) -> datetime:
    return timezone.localtime(moment).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
