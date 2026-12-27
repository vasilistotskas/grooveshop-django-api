"""Since when, and until when, each promotion offered what it did.

:func:`record_offer_periods` keeps ``OfferPeriod`` in step with what is
offered now. It compares the whole of it, so it does not matter which change
called it, and one that was missed is made up for by the next.
:func:`load_offer_timeline` reads the periods back for the price records.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from django import db
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from djmoney.money import Money

from core.db.locks import held_across_calls
from core.retention import delete_in_batches
from core.sweeps import advance_sweep, sweep_position
from product.models.product import Product
from promotion.engine.evaluation import PromotionEngine
from promotion.engine.results import NEW_LINE_PK, SimulatedLine
from promotion.engine.scope import matching_items
from promotion.enum import TargetScope
from promotion.models import OfferPeriod, Promotion
from promotion.offers import PricePromotions, load_offered_promotions

#: In ``core.models.SweepCursor``: when the last run over every product
#: began, and until when every product's price records are complete, which is
#: the beginning of the last run that ended.
_RUN_STARTED = "offer-prices-run-started"
_RECORDED_UNTIL = "offer-prices-recorded"

#: The fields of ``Promotion`` a price depends on, as they are kept in
#: ``OfferPeriod.terms``. The rows are read back by these names, so a new one
#: comes with a migration that gives it to the rows there are
#: (``tests/unit/promotion/test_offer_terms.py``).
_PLAIN = (
    "trigger",
    "target_scope",
    "benefit_type",
    "min_quantity",
    "exclude_discounted_products",
    "stackable",
    "priority",
    "is_shown",
)
_AMOUNTS = ("max_discount_amount", "min_subtotal")


def record_offer_periods(*, as_it_changes: bool) -> set[int]:
    """End the periods of what is not offered any longer, or on other terms,
    and begin those of what is. Returns the promotions that differed.

    *as_it_changes* says that the change has just been made, so what begins
    here began now. A run finds what no change noted, and that began earlier.

    A window (``starts_at``, ``ends_at``) is a part of the terms, so nothing
    has to happen as it opens or closes: one that is over ends its row with
    the next change, and does not count as a difference.
    """
    with (
        transaction.atomic(),
        held_across_calls(f"offer-periods:{db.connection.schema_name}"),
    ):
        # Read once the lock is held: another change is behind it.
        now = timezone.now()
        offered = (
            load_offered_promotions(
                Promotion.objects.filter(
                    Q(ends_at__isnull=True) | Q(ends_at__gt=now),
                    is_active=True,
                )
            )
            if PromotionEngine.is_enabled()
            else []
        )
        saved_at = dict(
            Promotion.objects.filter(
                pk__in=[promotion.pk for promotion in offered]
            ).values_list("pk", "updated_at")
        )
        # Saved while it was read, one can have its old terms and its new
        # lists here. That change is noted next: its note waits for the lock.
        torn = {
            promotion.pk
            for promotion in offered
            if saved_at.get(promotion.pk) != promotion.updated_at
        }
        begun = {
            promotion.pk: OfferPeriod(
                promotion_id=promotion.pk,
                terms=_terms_of(promotion),
                starts_at=promotion.starts_at,
                ends_at=promotion.ends_at,
                valid_from=now,
                start_was_seen=as_it_changes,
            )
            for promotion in offered
            if promotion.pk not in torn
        }
        ended = []
        differed: set[int] = set()
        for row in OfferPeriod.objects.filter(valid_to__isnull=True).exclude(
            promotion_id__in=torn
        ):
            same = begun.get(row.promotion_id)
            if same is not None and _offer(row) == _offer(same):
                del begun[row.promotion_id]
            else:
                ended.append(row.pk)
                if row.ends_at is None or row.ends_at > now:
                    differed.add(row.promotion_id)
        OfferPeriod.objects.filter(pk__in=ended).update(valid_to=now)
        OfferPeriod.objects.bulk_create(begun.values())
        return differed | begun.keys()


def _offer(period: OfferPeriod) -> tuple[Any, ...]:
    return period.terms, period.starts_at, period.ends_at


def _terms_of(promotion: Promotion) -> dict[str, Any]:
    """What a price depends on, of one read by ``load_offered_promotions``.
    A list its scope does not use is left out: it covers nothing."""
    scope = promotion.target_scope

    def ids(listed: Collection[int], used: bool) -> list[int]:
        return sorted(listed) if used else []

    return {
        **{name: getattr(promotion, name) for name in _PLAIN},
        "benefit_value": str(promotion.benefit_value),
        **{
            name: None if amount is None else str(amount.amount)
            for name in _AMOUNTS
            for amount in (getattr(promotion, name),)
        },
        "products": ids(
            promotion._included_product_ids, scope == TargetScope.PRODUCTS
        ),
        "categories": ids(
            promotion._included_category_ids, scope == TargetScope.CATEGORIES
        ),
        "excluded_products": ids(promotion._excluded_product_ids, True),
        "excluded_categories": ids(promotion._excluded_category_ids, True),
    }


def _promotion_of(period: OfferPeriod) -> Promotion:
    """The promotion as it was, for ``PromotionEngine``."""
    terms = period.terms
    promotion = Promotion(
        pk=period.promotion_id,
        benefit_value=Decimal(terms["benefit_value"]),
        **{name: terms[name] for name in _PLAIN if name != "is_shown"},
        **{
            name: Money(terms[name], settings.DEFAULT_CURRENCY)
            for name in _AMOUNTS
            if terms[name] is not None
        },
    )
    promotion.is_shown = terms["is_shown"]
    promotion._included_product_ids = set(terms["products"])
    promotion._included_category_ids = set(terms["categories"])
    promotion._excluded_product_ids = set(terms["excluded_products"])
    promotion._excluded_category_ids = set(terms["excluded_categories"])
    return promotion


@dataclass(frozen=True, slots=True)
class _Offered:
    promotion: Promotion
    start: datetime
    end: datetime | None
    #: It was not offered before *start*. Else it was offered from then on at
    #: the least.
    start_was_seen: bool


@dataclass(slots=True)
class OfferTimeline:
    """What was offered since *recorded*, the moment until which every
    product's price records are complete, if there is one."""

    recorded: datetime | None
    offered: list[_Offered]
    #: The moments a note changed the periods. Each compares them with all
    #: that is offered, so they were whole then.
    noted: set[datetime]
    _at: dict[datetime, PricePromotions] = field(default_factory=dict)

    def moments(
        self, product: Product, *, since: datetime, until: datetime
    ) -> list[datetime]:
        """When the price of *product* may have changed, from *since* up to
        *until*: as an offer that covers it began or ended."""
        moved = [
            (edge, offer.promotion)
            for offer in self.offered
            for edge in (offer.start, offer.end)
            if edge is not None and since <= edge <= until
        ]
        if not moved:
            return []
        line = SimulatedLine(NEW_LINE_PK, product, 1, product.final_price)
        return sorted(
            {
                edge
                for edge, promotion in moved
                if matching_items(promotion, [line])
            }
        )

    def noted_after(self, moment: datetime) -> datetime | None:
        return min((at for at in self.noted if at > moment), default=None)

    def at(self, moment: datetime) -> PricePromotions:
        if moment not in self._at:
            self._at[moment] = PricePromotions.of(
                offer.promotion
                for offer in self.offered
                if offer.start <= moment
                and (offer.end is None or moment < offer.end)
            )
        return self._at[moment]


def recorded_until() -> datetime | None:
    """The moment until which the price records of every product are
    complete. ``None`` in a store no run has ended in yet: it kept what it
    offered from its first day, and all of that is still to be worked out."""
    return sweep_position(_RECORDED_UNTIL)


def load_offer_timeline() -> OfferTimeline:
    recorded = recorded_until()
    periods = OfferPeriod.objects.all()
    if recorded is not None:
        periods = periods.filter(
            Q(valid_to__isnull=True) | Q(valid_to__gt=recorded),
            Q(ends_at__isnull=True) | Q(ends_at__gt=recorded),
        )
    rows = list(periods.order_by("promotion_id", "valid_from", "id"))
    noted = {
        moment
        for row in rows
        for moment in (row.valid_from, row.valid_to)
        if moment is not None
    }
    return OfferTimeline(recorded, list(_offered_in(rows)), noted)


def offered_since(
    promotion_ids: Collection[int],
    product: Product,
    page_price: Callable[[datetime], Money],
) -> dict[int, datetime]:
    """Since when each of these promotions, offered now, has been offered on
    *product* without a break and without getting worse. One is left out when
    nobody saw it begin: a later date counts the days it already ran as the
    days before it, and the price they are measured by can be too high.

    Terms edited meanwhile are the same offer when they take as much off as
    the ones before them, or more, at *page_price* of that moment.
    """
    since: dict[int, datetime] = {}
    before: dict[int, _Offered] = {}
    for offer in _offered_in(
        OfferPeriod.objects.filter(promotion_id__in=promotion_ids).order_by(
            "promotion_id", "valid_from", "id"
        )
    ):
        pk = offer.promotion.pk
        last, before[pk] = before.get(pk), offer
        price = page_price(offer.start)
        now_off = _taken_off(offer, product, price)
        then_off = (
            _taken_off(last, product, price)
            if last is not None and last.end == offer.start
            else None
        )
        if now_off is None or then_off is None or now_off < then_off:
            if offer.start_was_seen:
                since[pk] = offer.start
            else:
                since.pop(pk, None)
    return since


def _taken_off(
    offer: _Offered, product: Product, price: Money
) -> Decimal | None:
    return PromotionEngine.single_unit_discount_with(
        offer.promotion, beside=[], product=product, unit_price=price
    )


def _offered_in(rows: Iterable[OfferPeriod]) -> Iterator[_Offered]:
    """Each of *rows* with the promotion as it was, for the part of it that
    its window was open."""
    for row in rows:
        start = max(row.valid_from, row.starts_at or row.valid_from)
        end = min(
            (moment for moment in (row.valid_to, row.ends_at) if moment),
            default=None,
        )
        if end is None or start < end:
            yield _Offered(
                _promotion_of(row),
                start,
                end,
                # A window that opens while the row holds is a start by itself.
                row.start_was_seen or start > row.valid_from,
            )


def note_run_started() -> None:
    advance_sweep(_RUN_STARTED, timezone.now())


def run_started_at() -> datetime | None:
    """When the run over every product that is under way began."""
    return sweep_position(_RUN_STARTED)


def note_recorded_until(moment: datetime) -> None:
    """Nothing from before *moment* is left to work out: every product was
    recorded after it. It never goes back."""
    advance_sweep(_RECORDED_UNTIL, moment)


def forget_unread_periods() -> int:
    """Delete the periods nothing reads any longer, and return how many.

    A replay reads what ended after the records of every product were last
    complete. Of a promotion that is offered now all are kept: its open row
    says since when these terms run, and the ones before it since when it is
    offered without a break, on whatever terms (:func:`offered_since`). They
    go once it ends.
    """
    recorded = recorded_until()
    if recorded is None:
        return 0
    current = OfferPeriod.objects.filter(
        promotion_id=OuterRef("promotion_id"), valid_to__isnull=True
    )
    return delete_in_batches(
        OfferPeriod.objects.filter(~Exists(current), valid_to__lte=recorded)
    )
