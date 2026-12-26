"""Record the lower prices everybody was offered before the record existed.

``ProductOfferSpell`` begins with the release that added it, but a reduction
that starts within 30 days of it counts what was offered before. This writes
what the store's own rows prove, and names what they do not:

* a promotion keeps no history. Its row says what it offers since it was last
  saved, and its code since the code was, so that is where its time begins
  (:class:`KnownOffer`). What it offered before then, and one that is switched
  off or used up now, is reported, never guessed;
* the product at that time is read from its history row. A period in which it
  changed, or whose recorded page price the engine does not reach with the
  promotions known to have run, is counted as unproven and left out.

Only closed periods from before a product's first record are written, so a
second run finds nothing to add. No reference is worked out again: a
reduction in force keeps the one it was given.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import batched, pairwise

from django.apps import apps
from django.conf import settings
from django.db import transaction
from django.db.models import Min, Q
from django.utils import timezone
from djmoney.money import Money

from product.models.offer_spell import ProductOfferSpell
from product.models.price_spell import ProductPriceSpell
from product.models.product import Product
from product.pricing.constants import REFERENCE_WINDOW
from product.pricing.evaluation import OfferSpell
from product.pricing.service import (
    BATCH_SIZE,
    lower_offer,
    promotion_discount_of,
)
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import PromotionTrigger
from promotion.models import Promotion, PromotionCode
from promotion.offers import (
    OFFERS_PRICE,
    PricePromotions,
    any_order_wide,
    load_offered_promotions,
    scope_product_ids,
)
from vat.models import Vat

#: One save dates its spell a moment before its history row.
SAME_SAVE = timedelta(seconds=5)

#: What the engine reads of a product.
_STATE = ("price", "discount_percent", "vat_id", "category_id")

type _State = tuple
type _States = list[tuple[datetime, _State]]


@dataclass(frozen=True, slots=True)
class KnownOffer:
    """A promotion and the time its row proves it was offered as it is."""

    promotion: Promotion
    since: datetime
    until: datetime
    #: It may have been offered before ``since``, on terms nobody recorded.
    unknown_before: bool

    def covers(self, start: datetime, end: datetime) -> bool:
        return self.since <= start and end <= self.until


@dataclass
class OfferBackfill:
    """What the backfill found."""

    offers: list[KnownOffer] = field(default_factory=list)
    #: Promotions that may have run in the last 30 days and are switched off
    #: or used up now: when they ended is not recorded.
    unknown: list[int] = field(default_factory=list)
    products: int = 0
    periods: int = 0
    #: Periods of a product that its rows do not prove.
    unproven: int = 0


def backfill_offers(*, dry_run: bool) -> OfferBackfill:
    now = timezone.now()
    found = OfferBackfill()
    if not PromotionEngine.is_enabled():
        return found
    found.offers = _known_offers(now)
    known_ids = {offer.promotion.pk for offer in found.offers}
    found.unknown = list(
        Promotion.objects.filter(
            OFFERS_PRICE, updated_at__gt=now - REFERENCE_WINDOW
        )
        .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
        .exclude(pk__in=known_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for ids in batched(_product_ids(known_ids), BATCH_SIZE, strict=False):
        with transaction.atomic():
            _backfill_batch(ids, found, dry_run=dry_run)
    return found


def _known_offers(now: datetime) -> list[KnownOffer]:
    promotions = load_offered_promotions(
        Promotion.objects.filter(is_active=True)
        .filter(Q(starts_at__isnull=True) | Q(starts_at__lt=now))
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now - REFERENCE_WINDOW))
    )
    code_since = dict(
        PromotionCode.objects.publishable()
        .filter(promotion__in=[promotion.pk for promotion in promotions])
        .order_by()
        .values("promotion_id")
        .annotate(since=Min("updated_at"))
        .values_list("promotion_id", "since")
    )
    offers = []
    for promotion in promotions:
        began = max(
            promotion.created_at, promotion.starts_at or promotion.created_at
        )
        since = max(began, promotion.updated_at)
        if promotion.trigger == PromotionTrigger.CODE:
            since = max(since, code_since[promotion.pk])
        until = min(now, promotion.ends_at or now)
        if since < until:
            offers.append(
                KnownOffer(
                    promotion, since, until, unknown_before=began < since
                )
            )
    return offers


def _product_ids(promotion_ids: Collection[int]) -> Sequence[int]:
    if any_order_wide(promotion_ids):
        return list(
            Product._base_manager.order_by("pk").values_list("pk", flat=True)
        )
    return sorted(scope_product_ids(promotion_ids))


def _backfill_batch(
    ids: Collection[int], found: OfferBackfill, *, dry_run: bool
) -> None:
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
            spell, found.offers, recorded_from.get(product.pk)
        ):
            running = [
                offer.promotion
                for offer in found.offers
                if offer.covers(start, end)
            ]
            if not running:
                continue
            state = _state_during(product, states[product.pk], start, end)
            if state is None or state[2] not in rates:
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
) -> Iterator[tuple[datetime, datetime]]:
    """*spell* up to the product's first record, cut wherever the promotions
    known to run change."""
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
        edge
        for offer in offers
        for edge in (offer.since, offer.until)
        if start < edge < end
    }
    yield from pairwise(sorted({start, end, *edges}))


def _state_during(
    product: Product, states: _States, start: datetime, end: datetime
) -> _State | None:
    """What the engine read of the product all through the period, or
    ``None`` when it changed meanwhile or no row says."""
    if not states:
        # Not saved since the oldest history the store keeps.
        return tuple(getattr(product, name) for name in _STATE)
    before = [state for at, state in states if at <= start + SAME_SAVE]
    if not before:
        return None
    meanwhile = {state for at, state in states if start < at < end}
    return before[-1] if meanwhile <= {before[-1]} else None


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
