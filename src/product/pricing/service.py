"""Record what products cost, and freeze the reduction episode they are in.

The one writer of ``ProductPriceSpell`` and of the columns derived from
it (``Product.effective_price``, ``prior_price``, ``reduction_started_at``),
and of ``ProductOfferSpell``, the lower price everybody is offered beside
the page's.
Every path that can move a product's public price goes through here:

* ``Product.save`` (price, markdown, VAT, category, going on or off sale,
  selling out or back in stock) —
  ``plan_for_save`` / ``record_spells``, so the derived columns ride the
  same UPDATE;
* a ``Vat`` rate change — ``product.tasks.sync_price_records``;
* a promotion that lowers one of the two starting, ending or being edited,
  and a code everybody is shown being published or not any longer —
  ``promotion.offer_sync.drain_pending``, and ``request_catalogue_run`` for
  one on the whole order;
* the nightly ``product.tasks.reevaluate_price_episodes`` sweep, which
  repairs anything those missed (the promotions toggle, a release that
  saved products before this code ran).

Nothing else may write those columns, and no queryset ``update()`` may
change a price field: it would skip all of the above.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from djmoney.money import Money

from core.cache.invalidation import mark_surface_stale
from product.models.offer_spell import ProductOfferSpell
from product.models.price_spell import ProductPriceSpell
from product.models.product import PRICING_DERIVED_FIELDS, Product
from product.pricing.evaluation import (
    OfferSpell,
    PriceSpell,
    ReductionEpisode,
    evaluate_reduction,
)
from promotion.engine.evaluation import PromotionEngine
from promotion.models import Promotion
from promotion.offers import (
    PricePromotions,
    load_price_promotions,
    load_price_reducing_promotions,
)
lazy from product import availability, news
lazy from product import signals as product_signals

logger = logging.getLogger(__name__)

#: Product fields whose change can move the consumer price. A promotion can
#: cover the category.
PRICE_FIELDS = frozenset(
    {
        "price",
        "price_currency",
        "discount_percent",
        "vat",
        "vat_id",
        "category",
        "category_id",
    }
)

#: Products locked and rewritten per transaction by the bulk paths.
#: Soft-deleted products are included: their records stay current, so
#: restoring one needs no re-plan.
BATCH_SIZE = 500


@dataclass(frozen=True, slots=True)
class _History:
    #: The whole record: 30 days on sale can lie any time back.
    spells: tuple[PriceSpell, ...]
    open_spell_id: int | None
    #: The lower prices everybody was offered meanwhile.
    offers: tuple[OfferSpell, ...]
    open_offer_id: int | None


@dataclass(frozen=True, slots=True)
class _OfferedBefore:
    """The lower price everybody was offered until a save, worked out from
    what it is about to change; ``None`` when nobody was offered one."""

    price: Decimal | None


@dataclass(slots=True)
class PricePlan:
    """What one product's price records must become."""

    product: Product
    now: datetime
    effective_price: Decimal
    prior_price: Decimal | None
    reduction_started_at: datetime | None
    #: The current spell to close, when the price or being on sale changed.
    close_spell_id: int | None
    #: The spell to open; ``None`` when neither did.
    open_spell: PriceSpell | None
    #: The same of the lower price everybody is offered (``OfferSpell``):
    #: the one that ended and when, and what to record after it: the one that
    #: began, and before it one this save ends that no run had recorded yet.
    close_offer_id: int | None
    close_offer_at: datetime
    new_offers: list[OfferSpell]
    #: The product's own price: with VAT and its markdown, no promotion.
    own_price: Decimal
    #: ``effective_price`` had the save changed no price field: the same
    #: promotions, so the difference is the merchant's. ``None`` for a new
    #: product and outside a save.
    price_before: Decimal | None = None

    def differs_from(self, product: Product) -> bool:
        """Whether the derived columns of *product* are not the plan's."""
        return (
            product.effective_price != self.effective_price
            or product.prior_price != self.prior_price
            or product.reduction_started_at != self.reduction_started_at
        )

    def apply_to_product(self) -> None:
        self.product.effective_price = self.effective_price
        self.product.prior_price = self.prior_price
        self.product.reduction_started_at = self.reduction_started_at


def touches_price(update_fields: Collection[str] | None) -> bool:
    """Whether a ``save(update_fields=...)`` can change the consumer price."""
    return update_fields is None or not PRICE_FIELDS.isdisjoint(update_fields)


def crosses_zero(
    product: Product, update_fields: Collection[str] | None
) -> bool:
    """Whether a ``save(update_fields=...)`` that touches no price sells the
    product out or brings it back. Every sale asks: it reads the stored stock
    in the one query a sale makes for it (``product.availability``), and a
    record is written only for these two."""
    if update_fields is None or "stock" not in update_fields:
        return False
    availability.read_stored(product)
    # An expression (``F("stock") - n``) is not known before it is written.
    return isinstance(product.stock, int) and availability.availability_flipped(
        product
    )


def offer_moves(
    product: Product,
    stored: Product | None,
    update_fields: Collection[str] | None,
) -> bool:
    """Whether saving *product* over *stored* changes whether shoppers can
    buy it (``Product.is_offered``)."""
    if stored is None:
        return False
    after = _as_saved(product, stored, update_fields)
    return after.is_offered != stored.is_offered


def _as_saved(
    product: Product, stored: Product, update_fields: Collection[str] | None
) -> Product:
    """*stored* with what a save of *update_fields* takes from *product*, of
    the fields the price record reads."""
    if update_fields is None:
        return product
    saved = copy.copy(stored)
    for name in (PRICE_FIELDS | news.SALE_FIELDS | {"stock"}).intersection(
        update_fields
    ):
        if name != "vat":
            setattr(saved, name, getattr(product, name))
    if "vat" in update_fields:
        saved.vat = product.vat
    return saved


def _load_histories(product_ids: Collection[int]) -> dict[int, _History]:
    if not product_ids:
        return {}
    rows = (
        ProductPriceSpell.objects.filter(product_id__in=product_ids)
        # A spell opened and closed at one moment sorts before the open one.
        .order_by("product_id", "valid_from", "id")
        .values(
            "id", "product_id", "price", "valid_from", "valid_to", "on_sale"
        )
    )
    spells: dict[int, list[PriceSpell]] = {}
    open_ids: dict[int, int] = {}
    for row in rows:
        spells.setdefault(row["product_id"], []).append(
            PriceSpell(
                row["price"], row["valid_from"], row["valid_to"], row["on_sale"]
            )
        )
        if row["valid_to"] is None:
            open_ids[row["product_id"]] = row["id"]
    offers: dict[int, list[OfferSpell]] = {}
    open_offer_ids: dict[int, int] = {}
    for row in (
        ProductOfferSpell.objects.filter(product_id__in=product_ids)
        .order_by("product_id", "valid_from", "id")
        .values("id", "product_id", "price", "valid_from", "valid_to")
    ):
        offers.setdefault(row["product_id"], []).append(
            OfferSpell(row["price"], row["valid_from"], row["valid_to"])
        )
        if row["valid_to"] is None:
            open_offer_ids[row["product_id"]] = row["id"]
    return {
        product_id: _History(
            tuple(product_spells),
            open_ids.get(product_id),
            tuple(offers.get(product_id, ())),
            open_offer_ids.get(product_id),
        )
        for product_id, product_spells in spells.items()
    }


def promotion_discount_of(
    product: Product, promotions: Sequence[Promotion]
) -> Decimal:
    if not promotions:
        return Decimal(0)
    return PromotionEngine.single_unit_discount(
        list(promotions), product, product.final_price
    )


def price_paid(product: Product) -> Decimal:
    """What a customer would pay now for one unit of *product* as it stands,
    saved or not: its price with the promotions running now."""
    return product.final_price.amount - promotion_discount_of(
        product, load_price_reducing_promotions()
    )


def lower_offer(
    product: Product, promotions: PricePromotions, effective: Decimal
) -> Decimal | None:
    """The lowest price every shopper is offered one piece of *product* at,
    when it is below *effective*, the price of its page."""
    if not (promotions.codes or promotions.automatic):
        return None
    price = (
        product.final_price.amount
        - PromotionEngine.lowest_single_unit_discount(
            promotions.automatic,
            promotions.codes,
            product,
            product.final_price,
        )
    )
    return price if price < effective else None


def _plan(
    product: Product,
    history: _History | None,
    promotions: PricePromotions,
    now: datetime,
    *,
    before: _OfferedBefore | None = None,
) -> PricePlan:
    """What the records of *product* must become.

    *before* is given by a save of a product that is on sale. The runs that
    follow a promotion take minutes, so a code published just now may not be
    recorded yet, or one that ended still be: a reduction that starts or goes
    deeper with the save counts what was so all the same.
    """
    promotion_discount = promotion_discount_of(product, promotions.shown)
    effective = product.final_price.amount - promotion_discount
    is_reduction = product.discount_percent > 0 or promotion_discount > 0

    spells = list(history.spells) if history else []
    had_history = bool(spells)
    close_spell_id: int | None = None
    open_spell: PriceSpell | None = None
    on_sale = product.is_offered
    if (
        not spells
        or spells[-1].price != effective
        or spells[-1].on_sale != on_sale
    ):
        if spells:
            spells[-1] = replace(spells[-1], valid_to=now)
            close_spell_id = history.open_spell_id if history else None
        open_spell = PriceSpell(effective, now, None, on_sale)
        spells.append(open_spell)

    offers = list(history.offers) if history else []
    close_offer_id: int | None = None
    new_offers: list[OfferSpell] = []
    offered = lower_offer(product, promotions, effective) if on_sale else None
    running = offers[-1] if history and history.open_offer_id else None
    recorded = running.price if running else None
    close_offer_at = now
    unseen: Decimal | None = None
    if (
        before is not None
        and before.price != recorded
        and (open_spell is not None or before.price != offered)
    ):
        unseen = before.price
        if running and unseen is None:
            # It had ended: some time before now is all that is known.
            close_offer_at = max(running.valid_from, now - timedelta.resolution)
    if offered != recorded or unseen is not None:
        if history and running:
            offers[-1] = replace(running, valid_to=close_offer_at)
            close_offer_id = history.open_offer_id
        if unseen is not None:
            # Nothing says since when: only that it was so at this moment.
            new_offers.append(OfferSpell(unseen, now, now))
        if offered is not None:
            new_offers.append(OfferSpell(offered, now, None))
        offers += new_offers

    # A product with no spells yet is new to the records, so whatever
    # episode its columns carry is not its own (a duplicated product
    # copies the original's) and starts afresh.
    episode = (
        ReductionEpisode(product.reduction_started_at, product.prior_price)
        if had_history and product.reduction_started_at is not None
        else None
    )
    verdict = evaluate_reduction(
        spells=spells,
        offers=offers,
        is_reduction=is_reduction,
        episode=episode,
        now=now,
    )
    return PricePlan(
        product=product,
        now=now,
        effective_price=effective,
        prior_price=verdict.prior_price if verdict else None,
        reduction_started_at=verdict.started_at if verdict else None,
        close_spell_id=close_spell_id,
        open_spell=open_spell,
        close_offer_id=close_offer_id,
        close_offer_at=close_offer_at,
        new_offers=new_offers,
        own_price=product.final_price.amount,
    )


def stored_product(product: Product) -> Product | None:
    """*product* as the database has it, or ``None`` for a new one, for a
    save in this transaction to be planned from.

    The row is locked as the save's own UPDATE locks it, only sooner: a sale
    that sells the product out meanwhile waits, or is seen. So the order in
    which a transaction locks several products stays that of its saves."""
    if product.pk is None:
        return None
    return (
        Product._base_manager.select_for_update(of=("self",), no_key=True)
        .select_related("vat")
        .filter(pk=product.pk)
        .first()
    )


def _at_the_price_of(product: Product, stored: Product) -> Product:
    """An unsaved stand-in for *product* with the price fields of *stored*:
    what the promotions read of a product, and nothing else."""
    return Product(
        pk=product.pk,
        category_id=product.category_id,
        price=stored.price,
        discount_percent=stored.discount_percent,
        vat=stored.vat,
    )


def plan_for_save(
    product: Product,
    stored: Product | None,
    update_fields: Collection[str] | None = None,
) -> PricePlan:
    """Plan a product's records before it is saved, and set its columns.

    ``stored_product`` holds the row's lock, so no other save of the product
    writes a spell between this plan and ``record_spells``, which writes the
    spells once the product has a pk. The one-current-spell-per-product
    constraint stays the guard under it. The derived columns are assigned to
    the instance, so the save that follows writes them in the same statement.

    With ``update_fields`` only those fields are persisted, so the plan is
    built from *stored*, the row as it is (``stored_product``), with just
    those fields taken from the instance: an unsaved price on the instance is
    not a price anyone pays.
    """
    now = timezone.now()
    history = None
    subject = product
    if product.pk is not None:
        history = _load_histories([product.pk]).get(product.pk)
        if history is not None:
            # Another server may have opened the current spell by a clock a
            # little ahead. A spell cannot end before it began, and a sale
            # must not fail for that.
            now = max(
                now,
                *(
                    record[-1].valid_from
                    for record in (history.spells, history.offers)
                    if record
                ),
            )
        if stored is not None:
            subject = _as_saved(product, stored, update_fields)
    promotions = load_price_promotions()
    price_before: Decimal | None = None
    offered_before: _OfferedBefore | None = None
    if stored is not None:
        before = _at_the_price_of(subject, stored)
        price_before = before.final_price.amount - promotion_discount_of(
            before, promotions.shown
        )
        if stored.is_offered:
            offered_before = _OfferedBefore(
                lower_offer(
                    stored,
                    promotions,
                    stored.final_price.amount
                    - promotion_discount_of(stored, promotions.shown),
                )
            )
    plan = _plan(subject, history, promotions, now, before=offered_before)
    plan.price_before = price_before
    plan.product = product
    plan.apply_to_product()
    return plan


def preview_plans(products: Sequence[Product]) -> list[PricePlan]:
    """What saving each of *products* as it is in memory would record, read
    in a fixed number of queries; nothing is written or set."""
    now = timezone.now()
    histories = _load_histories([product.pk for product in products])
    promotions = load_price_promotions()
    return [
        _plan(product, histories.get(product.pk), promotions, now)
        for product in products
    ]


def record_spells(plans: Collection[PricePlan]) -> None:
    """Close the spells that ended and open the ones that began, of the
    page's price and of the lower one everybody is offered."""
    _record_offers(plans)
    opened = [
        (plan, plan.open_spell) for plan in plans if plan.open_spell is not None
    ]
    if not opened:
        return
    now = opened[0][0].now
    close_ids = [p.close_spell_id for p, _spell in opened if p.close_spell_id]
    if close_ids:
        ProductPriceSpell.objects.filter(pk__in=close_ids).update(valid_to=now)
    ProductPriceSpell.objects.bulk_create(
        ProductPriceSpell(
            product_id=plan.product.pk,
            price=Money(spell.price, settings.DEFAULT_CURRENCY),
            valid_from=now,
            on_sale=spell.on_sale,
        )
        for plan, spell in opened
    )


def _record_offers(plans: Collection[PricePlan]) -> None:
    ended: dict[datetime, list[int]] = {}
    for plan in plans:
        if plan.close_offer_id:
            ended.setdefault(plan.close_offer_at, []).append(
                plan.close_offer_id
            )
    for at, ids in ended.items():
        ProductOfferSpell.objects.filter(pk__in=ids).update(valid_to=at)
    begun = [
        ProductOfferSpell(
            product_id=plan.product.pk,
            price=Money(offer.price, settings.DEFAULT_CURRENCY),
            valid_from=offer.valid_from,
            valid_to=offer.valid_to,
        )
        for plan in plans
        for offer in plan.new_offers
    ]
    if begun:
        ProductOfferSpell.objects.bulk_create(begun)


def tell_shoppers(
    plan: PricePlan,
    stored: Product | None,
    move: news.SaleMove | None,
    update_fields: Collection[str] | None,
) -> None:
    """Send ``product_price_lowered``, and ``product_back_in_stock`` for a
    product that returns to sale, when the save just made is news to shoppers
    (the table in ``docs/product-pricing.md``). A restock while it is on sale
    is told by the history receiver, which every stock save reaches.

    *new_price* is the price recorded and shown (``effective_price``), so a
    message never does its own arithmetic. The price it replaced is not sent:
    the only old price a message names is ``announced_prior_price``."""
    product = plan.product
    if stored is None or news.is_untold():
        return
    lower_price: Decimal | None = None
    if move is news.SaleMove.RETURNED:
        due = news.return_news(
            stored,
            paid=plan.effective_price,
            own_price=plan.own_price,
            stock=news.saved_value(product, stored, "stock", update_fields),
        )
        lower_price = due.lower_price
        if due.back_in_stock:
            product_signals.product_back_in_stock.send(
                sender=Product, instance=product
            )
    elif (
        move is None
        and stored.is_purchasable
        and plan.price_before is not None
        and plan.effective_price < plan.price_before
    ):
        lower_price = plan.effective_price
    if lower_price is not None:
        product_signals.product_price_lowered.send(
            sender=Product, instance=product, new_price=lower_price
        )


def sync_product_prices(
    product_ids: Iterable[int], *, now: datetime | None = None
) -> set[int]:
    """Bring spells and derived columns in line with the live prices.

    For every given product: record a spell when its effective price
    or its being on sale differs from the current one, and re-evaluate its
    reduction episode. The lower price everybody is offered
    (``ProductOfferSpell``) is recorded in the same way.
    Idempotent — a product already in line is left untouched. Returns the
    ids of the products whose page changed: a new lower offer changes
    nothing a page, a list or the index shows.
    """
    ids = sorted(set(product_ids))
    now = now or timezone.now()
    promotions = load_price_promotions()
    changed: set[int] = set()
    for start in range(0, len(ids), BATCH_SIZE):
        chunk = ids[start : start + BATCH_SIZE]
        with transaction.atomic():
            products = list(
                Product._base_manager.select_for_update(of=("self",))
                .select_related("vat")
                .filter(pk__in=chunk)
                .order_by("pk")
            )
            histories = _load_histories([p.pk for p in products])
            plans = [
                _plan(product, histories.get(product.pk), promotions, now)
                for product in products
            ]
            touched = [
                plan
                for plan in plans
                if plan.open_spell is not None
                or plan.differs_from(plan.product)
            ]
            record_spells(plans)
            stale = [
                plan for plan in touched if plan.differs_from(plan.product)
            ]
            for plan in stale:
                plan.apply_to_product()
            Product._base_manager.bulk_update(
                [plan.product for plan in stale], list(PRICING_DERIVED_FIELDS)
            )
            changed.update(plan.product.pk for plan in touched)
    if changed:
        # ``bulk_update`` sends no ``post_save``, and a VAT edit, a
        # promotion window or the nightly sweep reach the price columns
        # only here; without this the storefront served the old prices
        # until the cache expired.
        mark_surface_stale("products")
    return changed
