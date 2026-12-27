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
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import BooleanField, DateTimeField, QuerySet, Value
from django.utils import timezone
from djmoney.money import Money

from core.cache.invalidation import mark_surface_stale
from product.models.category import ProductCategory
from product.models.offer_spell import ProductOfferSpell
from product.models.price_spell import ProductPriceSpell
from product.models.product import PRICING_DERIVED_FIELDS, Product
from product.pricing.evaluation import (
    OfferSpell,
    PriceSpell,
    ReductionEpisode,
    evaluate_reduction,
    prior_price_with_offer,
)
from promotion.engine.evaluation import PromotionEngine
from promotion.models import Promotion
from promotion.offer_periods import OfferTimeline, load_offer_timeline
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


@dataclass(slots=True)
class _Record[Spell: (PriceSpell, OfferSpell)]:
    """One of a product's two records, stored and then as a plan leaves it."""

    #: The whole of it: 30 days on sale can lie any time back.
    spells: list[Spell] = field(default_factory=list)
    #: How many of them are stored, and the row of the one that runs.
    stored: int = 0
    open_id: int | None = None
    #: When the plan ends that row.
    ended_at: datetime | None = None

    @property
    def current(self) -> Spell | None:
        last = self.spells[-1] if self.spells else None
        return last if last is not None and last.valid_to is None else None

    @property
    def begun(self) -> list[Spell]:
        """What the plan adds to the stored ones."""
        return self.spells[self.stored :]

    def end(self, at: datetime) -> None:
        current = self.current
        if current is None:
            return
        self.spells[-1] = replace(current, valid_to=at)
        if len(self.spells) == self.stored:
            self.ended_at = at


@dataclass(slots=True)
class _History:
    prices: _Record[PriceSpell] = field(default_factory=_Record)
    #: The lower prices everybody was offered meanwhile.
    offers: _Record[OfferSpell] = field(default_factory=_Record)
    #: The reduction in force.
    episode: ReductionEpisode | None = None

    def not_before(self, now: datetime) -> datetime:
        """*now*, or the moment after the last change of either record when
        that is not in the past: the plan before this one made it, another
        server by a clock a little ahead, or a run while this one waited for
        the row. So no spell ends as it begins, and each price that was
        offered comes before what replaced it."""
        changed = self.changed_at
        if changed is None or changed < now:
            return now
        return changed + timedelta.resolution

    @property
    def current(self) -> tuple[Decimal | None, Decimal | None]:
        """The price of the page, and the lower one offered beside it."""
        shown, offered = self.prices.current, self.offers.current
        return (
            shown.price if shown else None,
            offered.price if offered else None,
        )

    @property
    def changed_at(self) -> datetime | None:
        """The last change of either record."""
        return max(
            (
                record.spells[-1].valid_to or record.spells[-1].valid_from
                for record in (self.prices, self.offers)
                if record.spells
            ),
            default=None,
        )


@dataclass(slots=True)
class PricePlan:
    """What one product's price records must become."""

    product: Product
    now: datetime
    effective_price: Decimal
    prior_price: Decimal | None
    reduction_started_at: datetime | None
    #: Both records, with what is to be written.
    history: _History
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
        self.product.priced_at = self.now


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


#: What both records say of a spell, by the names ``_stored_spells`` reads.
_SPELL = ("id", "product_id", "price", "valid_from", "valid_to")


def _stored_spells(product_ids: Collection[int]) -> QuerySet:
    """Both records of the products, each spell with the name of its record:
    ``_SPELL``, then what only one of them says (``on_sale``,
    ``began_after``).

    One statement, so one snapshot: a run writes both in one transaction, and
    who reads them without the products' locks (``lowest_offer_now``,
    ``preview_plans``) would find the page's prices from before it beside the
    offers from after it."""
    of_them = {"product_id__in": product_ids}
    # Without the models' own order: the two are sorted together.
    prices = (
        ProductPriceSpell.objects.filter(**of_them)
        .order_by()
        .values_list(
            Value("prices"),
            *_SPELL,
            "on_sale",
            Value(None, output_field=DateTimeField()),
        )
    )
    offers = (
        ProductOfferSpell.objects.filter(**of_them)
        .order_by()
        .values_list(
            Value("offers"),
            *_SPELL,
            Value(None, output_field=BooleanField()),
            "began_after",
        )
    )
    # A spell opened and closed at one moment sorts before the open one.
    return prices.union(offers, all=True).order_by(
        "product_id", "valid_from", "id"
    )


def _load_histories(products: Collection[Product]) -> dict[int, _History]:
    """Of each of *products*, with the reduction its columns hold."""
    histories = {product.pk: _History() for product in products}
    if not histories:
        return histories
    for record, pk, product_id, *spell, on_sale, began_after in _stored_spells(
        histories
    ):
        history = histories[product_id]
        if record == "prices":
            _add_stored(history.prices, PriceSpell(*spell, on_sale), pk)
        else:
            _add_stored(history.offers, OfferSpell(*spell, began_after), pk)
    for product in products:
        # A product with no spells yet is new to the records, so whatever
        # episode its columns carry is not its own (a duplicated product
        # copies the original's) and starts afresh.
        if (
            histories[product.pk].prices.spells
            and product.reduction_started_at is not None
        ):
            histories[product.pk].episode = ReductionEpisode(
                product.reduction_started_at, product.prior_price
            )
    return histories


def _add_stored[Spell: (PriceSpell, OfferSpell)](
    record: _Record[Spell], spell: Spell, pk: int
) -> None:
    record.spells.append(spell)
    record.stored += 1
    if spell.valid_to is None:
        record.open_id = pk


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


def _prices_with(
    product: Product, promotions: PricePromotions
) -> tuple[Decimal, Decimal | None]:
    """The price of the page of *product*, and the lower one every shopper is
    offered beside it: none while nobody can buy it."""
    effective = product.final_price.amount - promotion_discount_of(
        product, promotions.shown
    )
    return effective, (
        lower_offer(product, promotions, effective)
        if product.is_offered
        else None
    )


def _plan(
    product: Product,
    history: _History,
    promotions: PricePromotions,
    now: datetime,
    *,
    began_after: datetime | None,
) -> PricePlan:
    """What the records of *product* must become. *history* is brought up to
    it: a second plan over it goes on from this one.

    *began_after* is the last moment what is new here is known not to have
    been so: *now* for what a save makes, and ``None`` for what a run finds
    once every change that was noted has been replayed."""
    effective, offered = _prices_with(product, promotions)
    now = _record(
        product, history, effective, offered, now, began_after=began_after
    )
    verdict = history.episode
    return PricePlan(
        product=product,
        now=now,
        effective_price=effective,
        prior_price=verdict.prior_price if verdict else None,
        reduction_started_at=verdict.started_at if verdict else None,
        history=history,
        own_price=product.final_price.amount,
    )


def _record(
    product: Product,
    history: _History,
    effective: Decimal,
    offered: Decimal | None,
    now: datetime,
    *,
    began_after: datetime | None,
) -> datetime:
    """Bring *history* up to these prices of *product*, and return the moment
    it says they are from. They began after *began_after*, where that is
    known."""
    now = history.not_before(now)
    on_sale = product.is_offered

    shown = history.prices.current
    if shown is None or shown.price != effective or shown.on_sale != on_sale:
        history.prices.end(now)
        history.prices.spells.append(PriceSpell(effective, now, None, on_sale))

    running = history.offers.current
    if offered != (running.price if running else None):
        history.offers.end(now)
        if offered is not None:
            history.offers.spells.append(
                OfferSpell(offered, now, None, began_after)
            )

    history.episode = evaluate_reduction(
        spells=history.prices.spells,
        offers=history.offers.spells,
        is_reduction=(
            product.discount_percent > 0
            or effective < product.final_price.amount
        ),
        episode=history.episode,
        now=now,
    )
    return now


def _replay(
    product: Product, history: _History, timeline: OfferTimeline, now: datetime
) -> None:
    """Bring *history* up to *now* through every moment an offer on *product*
    began or ended since its records were complete, each with what was
    offered then. A run comes later than the change it records, and may find
    the offer gone.

    **What is kept of the offers is believed when it explains the price that
    was seen, or from the next note on.** A period proves its offer and its
    end. That there is none proves nothing: the note of a change can be lost.
    A save or a run saw the live promotions, so when the periods give another
    price than it recorded, one of them is missing. Until a note has compared
    them with all that is offered they only add a lower price, never a higher
    one in the place of what was seen.

    The product has to be what it is now all that time. So it starts at the
    last change of a record, the last save that touched its price
    (``priced_at``) or the last change of its VAT rate, whichever is latest.
    """
    seen, beside = history.current
    if seen is None:
        return
    since = max(
        moment
        for moment in (
            timeline.recorded,
            history.changed_at,
            product.priced_at,
            product.vat.updated_at if product.vat else None,
        )
        if moment is not None
    )
    moments = timeline.moments(product, since=since, until=now)
    if not moments:
        return
    whole_from = (
        since
        if _prices_with(product, timeline.at(since)) == history.current
        else timeline.noted_after(since)
    )
    for moment, began_after in moments.items():
        effective, offered = _prices_with(product, timeline.at(moment))
        if whole_from is None or moment < whole_from:
            effective = min(effective, seen)
            offered = min(
                (
                    price
                    for price in (offered, beside)
                    if price is not None and price < effective
                ),
                default=None,
            )
        _record(
            product,
            history,
            effective,
            offered,
            moment,
            began_after=began_after,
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


def _plan_change(
    product: Product,
    stored: Product,
    *,
    history: _History,
    timeline: OfferTimeline,
    promotions: PricePromotions,
    now: datetime,
) -> PricePlan:
    """What the records of *stored* become once it is saved as *product*.

    The runs that follow a promotion take minutes, and a cart does not wait
    for them. So the records first catch up with what everybody could pay for
    *stored* until this moment, as a run would now, and the save's own change
    follows it: a promotion no run had recorded, automatic or with a code,
    begun or ended, counts for the reduction the save starts or deepens.
    """
    if stored.is_offered:
        _replay(stored, history, timeline, now)
        _plan(stored, history, promotions, now, began_after=None)
    return _plan(product, history, promotions, now, began_after=now)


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

    The records first catch up with *stored* (``_plan_change``).
    """
    now = timezone.now()
    promotions = load_price_promotions()
    if stored is None:
        plan = _plan(product, _History(), promotions, now, began_after=now)
    else:
        subject = _as_saved(product, stored, update_fields)
        history = _load_histories([stored])[stored.pk]
        plan = _plan_change(
            subject,
            stored,
            history=history,
            timeline=load_offer_timeline(),
            promotions=promotions,
            now=now,
        )
        before = _at_the_price_of(subject, stored)
        plan.price_before = before.final_price.amount - promotion_discount_of(
            before, promotions.shown
        )
    plan.product = product
    plan.apply_to_product()
    return plan


def preview_plans(products: Sequence[Product]) -> list[PricePlan]:
    """What saving each of *products*, which are stored, as it is in memory
    would record, read in a fixed number of queries; nothing is written or
    set."""
    now = timezone.now()
    stored = (
        Product._base_manager.select_related("vat")
        .filter(pk__in=[product.pk for product in products])
        .in_bulk()
    )
    # Before the records: no row is locked (``load_offer_timeline``).
    timeline = load_offer_timeline()
    histories = _load_histories(stored.values())
    promotions = load_price_promotions()
    return [
        _plan_change(
            product,
            stored[product.pk],
            history=histories[product.pk],
            timeline=timeline,
            promotions=promotions,
            now=now,
        )
        for product in products
    ]


@dataclass(frozen=True, slots=True)
class LowestOffer:
    """The lowest price everybody can pay for a product, with an offer beside
    the price of its page."""

    price: Decimal
    #: ``None`` when no reduction may be announced beside it.
    prior_price: Decimal | None


def lowest_offer_now(
    product: Product, promotions: PricePromotions
) -> LowestOffer | None:
    """The lowest price an offer gives everybody now for *product*, as it is
    stored, or ``None`` without one.

    Judged from what the records become now, as a run would make them, with
    nothing written: what is not recorded yet counts, and nothing says since
    when what no change explains has run. So a change that commits between
    these reads announces nothing it should not."""
    now = timezone.now()
    # Before the records: no row is locked (``load_offer_timeline``).
    timeline = load_offer_timeline()
    history = _load_histories([product])[product.pk]
    _replay(product, history, timeline, now)
    _plan(product, history, promotions, now, began_after=None)
    current = history.offers.current
    if current is None:
        return None
    return LowestOffer(
        current.price,
        prior_price_with_offer(
            spells=history.prices.spells,
            offers=history.offers.spells,
            now=history.not_before(now),
        ),
    )


def record_spells(plans: Collection[PricePlan]) -> None:
    """Close the spells that ended and open the ones that began, of the
    page's price and of the lower one everybody is offered."""
    _write(
        ProductPriceSpell,
        [(plan.product, plan.history.prices) for plan in plans],
    )
    _write(
        ProductOfferSpell,
        [(plan.product, plan.history.offers) for plan in plans],
    )


def _write[Row: (ProductPriceSpell, ProductOfferSpell)](
    model: type[Row],
    records: Collection[
        tuple[Product, _Record[PriceSpell] | _Record[OfferSpell]]
    ],
) -> None:
    ended: dict[datetime, list[int]] = {}
    for _product, record in records:
        if record.ended_at is not None and record.open_id is not None:
            ended.setdefault(record.ended_at, []).append(record.open_id)
    for at, ids in ended.items():
        model._default_manager.filter(pk__in=ids).update(valid_to=at)
    begun = [
        model(
            product_id=product.pk,
            **{
                **asdict(spell),
                "price": Money(spell.price, settings.DEFAULT_CURRENCY),
            },
        )
        for product, record in records
        for spell in record.begun
    ]
    if begun:
        model._default_manager.bulk_create(begun)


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


def end_prices_with_category(category: ProductCategory) -> None:
    """Say that the products of *category*, and of those below it, are
    priced until now, as it is deleted.

    The delete empties their category with one UPDATE and saves none of them.
    What an offer gave them while they had it is not worked out later, when
    they would seem to have had none all along. In the delete's transaction.
    """
    branch = Product._base_manager.filter(
        category__in=category.get_descendants(include_self=True)
    )
    # In the order every writer of several products locks them.
    list(
        branch.select_for_update(of=("self",), no_key=True)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    branch.update(priced_at=timezone.now())


def sync_product_prices(
    product_ids: Iterable[int], *, now: datetime | None = None
) -> set[int]:
    """Bring spells and derived columns in line with the live prices.

    For every given product: record a spell when its effective price
    or its being on sale differs from the current one, and re-evaluate its
    reduction episode. The lower price everybody is offered
    (``ProductOfferSpell``) is recorded in the same way.
    Idempotent — a product already in line is left untouched. Returns the
    ids of the products whose own price changed: a lower offer is said by
    its row alone, which does not wait for the record (``lowest_offer_now``).
    """
    ids = sorted(set(product_ids))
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
            # Read once the rows are held: a save, or a promotion that ended,
            # while this waited for them is behind it.
            histories = _load_histories(products)
            # Before the promotions are read: one that commits in between is
            # noted after this moment, and the next run replays it.
            moment = now or timezone.now()
            timeline = load_offer_timeline()
            promotions = load_price_promotions()
            for product in products:
                _replay(product, histories[product.pk], timeline, moment)
            plans = [
                _plan(
                    product,
                    histories[product.pk],
                    promotions,
                    moment,
                    began_after=None,
                )
                for product in products
            ]
            touched = [
                plan
                for plan in plans
                if plan.history.prices.begun or plan.differs_from(plan.product)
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
