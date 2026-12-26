"""Record the lower prices everybody was offered before the record existed.

``ProductOfferSpell`` begins with the release that added it, but a reduction
that starts within 30 days of it counts what was offered before. This writes
what the store's own rows prove, and names what they do not:

* the promotions, and since when each was offered as it is, are
  ``offer_evidence``'s;
* the product at that time is read from its history row, and a period is cut
  where it, or the categories above it, changed. A part that no row tells of,
  or whose recorded page price the engine does not reach with the promotions
  known to have run, is counted as unproven and left out.

Only closed periods from before a product's first record are written, so a
second run finds nothing to add. No reference is worked out again: a
reduction in force keeps the one it was given.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched, pairwise

from django.apps import apps
from django.conf import settings
from django.db import transaction
from django.db.models import Min
from django.utils import timezone
from djmoney.money import Money

from product.models.offer_spell import ProductOfferSpell
from product.models.price_spell import ProductPriceSpell
from product.models.product import Product
from product.pricing.evaluation import OfferSpell
from product.pricing.offer_evidence import (
    KnownOffer,
    OfferEvidence,
    offers_of_the_last_30_days,
    tree_dates,
)
from product.pricing.service import (
    BATCH_SIZE,
    lower_offer,
    promotion_discount_of,
)
from promotion.models import Promotion
from promotion.offers import (
    PricePromotions,
    any_order_wide,
    scope_product_ids,
)
from vat.models import Vat

#: One save dates its spell a moment before its history row.
SAME_SAVE = timedelta(seconds=5)

#: What the engine reads of a product.
_STATE = ("price", "discount_percent", "vat_id", "category_id")

type _State = tuple
type _States = list[tuple[datetime, _State]]


@dataclass
class OfferBackfill:
    """What the backfill found."""

    evidence: OfferEvidence
    products: int = 0
    periods: int = 0
    #: Periods of a product that its rows do not prove.
    unproven: int = 0


def backfill_offers(*, dry_run: bool) -> OfferBackfill:
    found = OfferBackfill(offers_of_the_last_30_days(timezone.now()))
    ids = _product_ids({offer.promotion.pk for offer in found.evidence.known})
    trees = tree_dates()
    for batch in batched(ids, BATCH_SIZE, strict=False):
        with transaction.atomic():
            _backfill_batch(batch, found, trees, dry_run=dry_run)
    return found


def _product_ids(promotion_ids: Collection[int]) -> Sequence[int]:
    if any_order_wide(promotion_ids):
        return list(
            Product._base_manager.order_by("pk").values_list("pk", flat=True)
        )
    return sorted(scope_product_ids(promotion_ids))


def _backfill_batch(
    ids: Collection[int],
    found: OfferBackfill,
    trees: dict[int, datetime],
    *,
    dry_run: bool,
) -> None:
    offers = found.evidence.known
    # The lock every writer of the records takes first.
    products = {
        product.pk: product
        for product in Product._base_manager.select_for_update(of=("self",))
        .filter(pk__in=ids)
        .order_by("pk")
    }
    recorded_from = dict(
        ProductOfferSpell.objects.filter(product_id__in=ids)
        .order_by()
        .values("product_id")
        .annotate(since=Min("valid_from"))
        .values_list("product_id", "since")
    )
    states: dict[int, _States] = defaultdict(list)
    for pk, at, *state in (
        apps.get_model("product", "HistoricalProduct")
        .objects.filter(id__in=ids)
        .order_by("id", "history_date", "history_id")
        .values_list("id", "history_date", *_STATE)
    ):
        states[pk].append((at, tuple(state)))
    rates = {vat.pk: vat for vat in Vat.objects.all()}

    offered: dict[int, list[OfferSpell]] = defaultdict(list)
    for spell in ProductPriceSpell.objects.filter(
        product_id__in=ids, on_sale=True
    ).order_by("product_id", "valid_from", "id"):
        product = products[spell.product_id]
        for start, end in _pieces(
            spell,
            offers,
            recorded_from.get(product.pk),
            _edges_of(product, states[product.pk], trees),
        ):
            running = [
                offer.promotion for offer in offers if offer.covers(start, end)
            ]
            if not running:
                continue
            state = _state_at(product, states[product.pk], start)
            if (
                state is None
                or state[2] not in rates
                or not _tree_stood(state[3], running, trees, start)
            ):
                found.unproven += 1
                continue
            then = _product_as(product, state, rates)
            promotions = PricePromotions.of(running)
            page_price = then.final_price.amount - promotion_discount_of(
                then, promotions.shown
            )
            if page_price != spell.price.amount:
                found.unproven += 1
                continue
            price = lower_offer(then, promotions, page_price)
            if price is not None:
                _extend(offered[product.pk], OfferSpell(price, start, end))

    rows = [
        ProductOfferSpell(
            product_id=pk,
            price=Money(period.price, settings.DEFAULT_CURRENCY),
            valid_from=period.valid_from,
            valid_to=period.valid_to,
        )
        for pk, periods in offered.items()
        for period in periods
    ]
    if rows and not dry_run:
        ProductOfferSpell.objects.bulk_create(rows)
    found.products += len(offered)
    found.periods += len(rows)


def _pieces(
    spell: ProductPriceSpell,
    offers: Sequence[KnownOffer],
    recorded_from: datetime | None,
    product_edges: Collection[datetime],
) -> Iterator[tuple[datetime, datetime]]:
    """*spell* up to the product's first record, cut wherever the promotions
    known to run, the product or the categories above it change."""
    last = max(offer.until for offer in offers)
    end = min(
        moment
        for moment in (spell.valid_to, recorded_from, last)
        if moment is not None
    )
    start = spell.valid_from
    if start >= end:
        return
    edges = {
        *product_edges,
        *(edge for offer in offers for edge in (offer.since, offer.until)),
    }
    yield from pairwise(
        sorted({start, end, *(edge for edge in edges if start < edge < end)})
    )


def _edges_of(
    product: Product, states: _States, trees: dict[int, datetime]
) -> set[datetime]:
    """When what the engine reads of the product changed."""
    categories = {product.category_id, *(state[3] for _at, state in states)}
    return {trees[pk] for pk in categories if pk in trees} | {
        at for (_before, was), (at, state) in pairwise(states) if state != was
    }


def _tree_stood(
    category_id: int | None,
    running: Collection[Promotion],
    trees: dict[int, datetime],
    start: datetime,
) -> bool:
    """Whether what *running* covers by category is known since *start*. A
    category that is gone took itself off their lists, so it proves nothing."""
    if category_id is None:
        return True
    since = trees.get(category_id)
    if since is None:
        return False
    return since <= start or not any(
        promotion._included_category_ids or promotion._excluded_category_ids
        for promotion in running
    )


def _state_at(
    product: Product, states: _States, start: datetime
) -> _State | None:
    """What the engine read of the product from *start* on, or ``None`` when
    no row says."""
    if not states:
        # Not saved since the oldest history the store keeps. A category that
        # was deleted emptied the product's without a row.
        return (
            None
            if product.category_id is None
            else tuple(getattr(product, name) for name in _STATE)
        )
    return next(
        (state for at, state in reversed(states) if at <= start + SAME_SAVE),
        None,
    )


def _product_as(
    product: Product, state: _State, rates: dict[int, Vat]
) -> Product:
    price, discount_percent, vat_id, category_id = state
    return Product(
        pk=product.pk,
        category_id=category_id,
        price=price,
        discount_percent=discount_percent,
        vat=rates[vat_id],
    )


def _extend(periods: list[OfferSpell], period: OfferSpell) -> None:
    last = periods[-1] if periods else None
    if (
        last is not None
        and last.valid_to == period.valid_from
        and last.price == period.price
    ):
        periods[-1] = OfferSpell(last.price, last.valid_from, period.valid_to)
    else:
        periods.append(period)
