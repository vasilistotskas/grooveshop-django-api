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

``manage.py prepare_release`` runs it, before the pods of the release that
reads the record: a reduction would else begin beside an earlier price that
the record had yet to lower, and keep it.

The release may not serve after it: a later step can stop the deploy. Nobody
goes on with the record then, until the next deploy runs this again. So every
row it writes is closed, at the latest at the moment it runs, and it goes on
from the end of a product's last one. A product whose row is open has the live
record, and is left alone. What is offered from then on is recorded by the
price run it queues (``queue_price_run``). No reference is worked out again: a
reduction in force keeps the one it was given.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import batched, pairwise

from django import db
from django.apps import apps
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Max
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
    scope_category_ids,
    scope_product_ids,
)
from tenant.migration_helpers import AFTER_THE_DEPLOY
from tenant.models import DeferredDispatch
from vat.models import Vat
lazy from product.tasks import reevaluate_price_episodes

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


def queue_price_run() -> None:
    """Have every price of the store recorded once the new release serves.

    One run waits, however many times the deploy is tried. A migration would
    queue it once: after a deploy that stopped, the release before does that
    run, which records no offer, and the deploy that goes live has none.
    """
    if not Product._base_manager.exists():
        return
    schema_name = db.connection.schema_name
    due = timezone.now() + AFTER_THE_DEPLOY
    waiting = DeferredDispatch.objects.filter(
        task_name=reevaluate_price_episodes.name, schema_name=schema_name
    )
    if not waiting.update(next_attempt_at=due):
        DeferredDispatch.objects.create(
            task_name=reevaluate_price_episodes.name,
            headers={"_schema_name": schema_name},
            schema_name=schema_name,
            next_attempt_at=due,
        )


def _product_ids(promotion_ids: Collection[int]) -> Sequence[int]:
    if any_order_wide(promotion_ids):
        return list(
            Product._base_manager.order_by("pk").values_list("pk", flat=True)
        )
    # And the products that have left one of their categories.
    were_there = (
        apps.get_model("product", "HistoricalProduct")
        .objects.filter(category_id__in=scope_category_ids(promotion_ids))
        .order_by()
        .values_list("id", flat=True)
        .distinct()
    )
    return sorted({*scope_product_ids(promotion_ids), *were_there})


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
    recorded_until: dict[int, datetime] = {}
    for pk, rows_ended, until, recorded in (
        ProductOfferSpell.objects.filter(product_id__in=ids)
        .order_by()
        .values("product_id")
        .annotate(
            ended=Count("valid_to"), until=Max("valid_to"), rows=Count("pk")
        )
        .values_list("product_id", "ended", "until", "rows")
    ):
        if rows_ended < recorded:
            del products[pk]
        else:
            recorded_until[pk] = until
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
        product_id__in=products, on_sale=True
    ).order_by("product_id", "valid_from", "id"):
        product = products[spell.product_id]
        for start, end in _pieces(
            spell,
            offers,
            recorded_until.get(product.pk),
            _edges_of(product, states[product.pk], trees),
        ):
            running = [
                offer.promotion for offer in offers if offer.covers(start, end)
            ]
            if not running:
                continue
            may_have_been = _states_at(
                product,
                states[product.pk],
                start,
                spell_begins=start == spell.valid_from,
            )
            if not all(
                state[2] in rates
                and _tree_stood(state[3], running, trees, start)
                for state in may_have_been
            ):
                found.unproven += 1
                continue
            prices = _offered_beside(
                spell.price.amount,
                [_product_as(product, state, rates) for state in may_have_been],
                PricePromotions.of(running),
            )
            if len(prices) != 1:
                found.unproven += 1
                continue
            price = prices.pop()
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
    recorded_until: datetime | None,
    product_edges: Collection[datetime],
) -> Iterator[tuple[datetime, datetime]]:
    """*spell* from the end of the product's record on, cut wherever the
    promotions known to run, the product or the categories above it change."""
    last = max(offer.until for offer in offers)
    end = min(moment for moment in (spell.valid_to, last) if moment is not None)
    start = max(
        moment
        for moment in (spell.valid_from, recorded_until)
        if moment is not None
    )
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


def _states_at(
    product: Product, states: _States, start: datetime, *, spell_begins: bool
) -> list[_State]:
    """What the engine may have read of the product from *start* on: none
    when no row says, and two where a spell of its price begins. The row of
    the save that began it comes a moment after it, and a row that comes then
    may be another's, after a promotion began the spell."""
    if not states:
        # Not saved since the oldest history the store keeps. A category that
        # was deleted emptied the product's without a row.
        return (
            []
            if product.category_id is None
            else [tuple(getattr(product, name) for name in _STATE)]
        )
    held = [state for at, state in states if at <= start][-1:]
    if not spell_begins:
        return held
    return (
        held
        + [state for at, state in states if start < at <= start + SAME_SAVE][:1]
    )


def _offered_beside(
    page_price: Decimal, may_have_been: list[Product], running: PricePromotions
) -> set[Decimal | None]:
    """What everybody was offered while the page said *page_price*, by each
    of the products it *may have been* that explains that price: the lower
    price, or ``None`` for none."""
    return {
        lower_offer(product, running, page_price)
        for product in may_have_been
        if product.final_price.amount
        - promotion_discount_of(product, running.shown)
        == page_price
    }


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
