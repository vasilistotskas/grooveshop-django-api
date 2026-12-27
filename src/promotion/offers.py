"""Which products are "on offer" — the one definition every surface uses.

A product is on offer when it carries a product-level markdown
(``discount_percent > 0``) or when a live, automatic, scoped promotion
covers it. The search index (``on_offer``), the product list/detail API
(``offer_kind``) and the search-result cards all read the SQL expression
built here, so the filter a shopper clicks and the badge a card shows
cannot disagree.

Rules for the promotion branch (``covered_by_live_promotion``):

* AUTOMATIC only — a code promotion advertises nothing until typed.
* ``target_scope`` PRODUCTS or CATEGORIES (category scope includes the
  subtree, like ``engine.scope.matching_items``). ORDER-scope
  promotions never mark a product: every product would be on offer. One
  that lowers every unit price still moves what a product costs
  (``price_reducing_promotions``).
* Benefit PERCENTAGE, FIXED_AMOUNT, BXGY or FREE_GIFT; FREE_SHIPPING is
  a shipping perk, not a price offer.
* Live (active, inside the window) and, through ``publicly_listable``,
  not past ``usage_limit_total`` — the same filter the ``/offers`` page
  uses, so no surface advertises what the cart would refuse.
* ``excluded_products`` / ``excluded_categories`` (subtree) remove the
  product from the promotion.
* ``exclude_discounted_products`` needs no clause: it only removes
  products that carry a markdown, and a markdown product is already
  ``MARKDOWN``, which outranks ``PROMOTION``.

The reward side of a BXGY/FREE_GIFT promotion (the gift product) is not
marked: the offer is on the products the shopper buys.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Exists,
    ExpressionWrapper,
    OuterRef,
    Prefetch,
    Q,
    Value,
    When,
)

from product.models.category import ProductCategory
from product.models.product import Product
from promotion.engine.evaluation import PromotionEngine
from promotion.engine.scope import attach_scopes
from promotion.enum import (
    BenefitType,
    OfferKind,
    PromotionTrigger,
    TargetScope,
)
from promotion.managers.promotion import PromotionQuerySet
from promotion.models import Promotion, PromotionCode

#: What makes a promotion an offer on products, live or not.
_ON_PRODUCTS = Q(
    trigger=PromotionTrigger.AUTOMATIC,
    target_scope__in=(TargetScope.PRODUCTS, TargetScope.CATEGORIES),
)

#: What makes it lower a product's price in itself, live or not
#: (``price_reducing_promotions``).
REDUCES_PRICE = Q(
    Q(max_discount_amount__isnull=True) | Q(max_discount_amount=0),
    trigger=PromotionTrigger.AUTOMATIC,
    benefit_type=BenefitType.PERCENTAGE,
    min_quantity__isnull=True,
    min_subtotal__isnull=True,
    first_order_only=False,
    usage_limit_per_customer__isnull=True,
)

#: What can make one piece of a product cost less to every shopper who buys it
#: alone, live or not and with a code or not (``load_price_promotions``). A
#: minimum amount is judged for each product, by the engine: the piece may meet
#: it. No piece meets a minimum of two.
OFFERS_PRICE = Q(
    Q(min_quantity__isnull=True) | Q(min_quantity__lte=1),
    Q(benefit_type=BenefitType.PERCENTAGE)
    | Q(
        benefit_type=BenefitType.FIXED_AMOUNT,
        target_scope__in=(TargetScope.PRODUCTS, TargetScope.CATEGORIES),
    ),
    first_order_only=False,
)


def _advertised():
    return Promotion.objects.live().publicly_listable()


def live_offer_promotions():
    """Promotions that can make a product count as on offer right now."""
    return (
        _advertised()
        .filter(_ON_PRODUCTS)
        .exclude(benefit_type=BenefitType.FREE_SHIPPING)
    )


def price_reducing_promotions():
    """Promotions that lower a product's unit price whatever the cart holds.

    A percentage off products, categories or the whole order, with no
    ceiling, no minimum quantity, no minimum subtotal, no first-order
    restriction and no per-customer limit. A conditional promotion (and a
    buy-X-get-Y or gift) is a deal on a basket, not a price the product is
    offered at, so it neither moves the price a listing shows nor is a
    reduction to announce.

    Every cart takes at least such a percentage off each unit, whatever
    else it holds (``promotion.engine.lines``). A fixed amount, or a
    percentage with a ceiling, is given once: a cart with a second unit or
    another product of it pays more for this one than its page would say.
    """
    return _advertised().filter(REDUCES_PRICE)


def load_price_reducing_promotions() -> list[Promotion]:
    """``price_reducing_promotions`` ready for ``PromotionEngine``.

    Empty while promotions are off (plan or merchant toggle): the cart
    engine then grants nothing, so no price may reflect one. Scope
    relations and category subtrees are loaded once, so pricing many
    products against the result costs no further queries.
    """

    if not PromotionEngine.is_enabled():
        return []
    promotions = list(
        price_reducing_promotions().with_scope_relations().order_by("pk")
    )
    attach_scopes(promotions)
    return promotions


@dataclass(frozen=True, slots=True)
class PricePromotions:
    """The promotions a product's price records are worked out from, ready
    for ``PromotionEngine``."""

    #: Those the page's price holds (``price_reducing_promotions``).
    shown: list[Promotion]
    #: Every automatic one that makes a piece bought alone cheaper: the
    #: shown ones, and an amount or a percentage with a ceiling, which an
    #: order gets once.
    automatic: list[Promotion]
    #: Those that do so with a code every shopper may be shown.
    codes: list[Promotion]

    @classmethod
    def of(cls, offered: Iterable[Promotion]) -> PricePromotions:
        """*offered* as ``load_offered_promotions`` read them."""
        offered = list(offered)
        automatic = [
            promotion
            for promotion in offered
            if promotion.trigger == PromotionTrigger.AUTOMATIC
        ]
        return cls(
            shown=[promotion for promotion in automatic if promotion.is_shown],
            automatic=automatic,
            codes=[
                promotion
                for promotion in offered
                if promotion.trigger == PromotionTrigger.CODE
            ],
        )


def load_price_promotions() -> PricePromotions:
    """What lowers a product's price now, on its page or only in the cart.

    ``codes`` and ``automatic`` hold what is offered to everybody
    (``OFFERS_PRICE``), the measure of an announced reduction (Commission
    notice 2021/C 526/02, 2.3; Code of Conduct, ΦΕΚ Β' 1140/2025, questions
    33 and 34):

    * a minimum amount or quantity the piece does not meet by itself is an
      offer under a condition, which the rule leaves out (the Code, par. 58).
      One it meets asks for nothing
      (``PromotionEngine.lowest_single_unit_discount``);
    * "first order only" picks shoppers by what they bought before, so it is
      not offered to all. A limit per customer is: everybody gets it;
    * a fixed amount off the whole order is left out by the decision of
      #1384, not by the texts: it names no product or category it makes
      cheaper, though a piece bought alone costs less with it.

    Read in one pass, like :func:`load_price_reducing_promotions`.
    """
    if not PromotionEngine.is_enabled():
        return PricePromotions([], [], [])
    return PricePromotions.of(load_offered_promotions(Promotion.objects.live()))


def load_offered_promotions(promotions: PromotionQuerySet) -> list[Promotion]:
    """Those of *promotions* that offer everybody a lower price, ready for
    ``PromotionEngine`` and :meth:`PricePromotions.of`."""
    offered = list(
        promotions.publicly_listable()
        .filter(OFFERS_PRICE)
        .annotate(
            is_shown=ExpressionWrapper(
                REDUCES_PRICE, output_field=BooleanField()
            )
        )
        # Of the products only the id is read, and there can be thousands.
        .prefetch_related(
            Prefetch("products", Product.objects.only("pk")),
            Prefetch("excluded_products", Product.objects.only("pk")),
            "categories",
            "excluded_categories",
        )
        .order_by("pk")
    )
    attach_scopes(offered)
    return offered


def load_listed_promotions() -> list[Promotion]:
    """Every live promotion a shopper may be told of, with its texts, its
    published codes (``publishable_codes``, the one to show first) and its
    scope, ready for ``PromotionEngine``. Each says whether it can be a price
    of one piece (``OFFERS_PRICE``) and whether the page's price holds it
    (``REDUCES_PRICE``). Read once for all that a product's page asks of
    them. Empty while promotions are off."""
    if not PromotionEngine.is_enabled():
        return []
    promotions = list(
        _advertised()
        .for_list()
        .with_scope_relations()
        .annotate(
            is_shown=ExpressionWrapper(
                REDUCES_PRICE, output_field=BooleanField()
            ),
            offers_price=ExpressionWrapper(
                OFFERS_PRICE, output_field=BooleanField()
            ),
        )
        .prefetch_related(
            Prefetch(
                "codes",
                queryset=PromotionCode.objects.publishable().order_by(
                    "created_at", "pk"
                ),
                to_attr="publishable_codes",
            ),
            "products__translations",
            "get_products__translations",
            "categories__translations",
        )
        .order_by("priority", "id")
    )
    attach_scopes(promotions)
    return promotions


def _in_category_subtree(categories, prefix: str):
    """Narrow ``categories`` to the ones that contain the product's category,
    from a subquery of a subquery of the product's row.

    MPTT: a category contains another when it shares its tree and its
    ``lft``/``rght`` range spans the other's.
    """

    def ref(field: str):
        return OuterRef(OuterRef(f"{prefix}category__{field}"))

    return categories.filter(
        tree_id=ref("tree_id"), lft__lte=ref("lft"), rght__gte=ref("rght")
    )


def covered_by_live_promotion(prefix: str = ""):
    """``Exists`` expression: a live offer promotion covers the product.

    ``prefix`` locates the product from the queryset's own model:
    ``""`` on ``Product``, ``"master__"`` on ``ProductTranslation``.
    """

    nested_product_pk = OuterRef(OuterRef(f"{prefix}pk"))

    includes_product = Exists(
        Promotion.products.through.objects.filter(
            promotion_id=OuterRef("pk"), product_id=nested_product_pk
        )
    )
    includes_category = Exists(
        _in_category_subtree(
            ProductCategory.objects.filter(promotions=OuterRef("pk")),
            prefix,
        )
    )
    excludes_product = Exists(
        Promotion.excluded_products.through.objects.filter(
            promotion_id=OuterRef("pk"), product_id=nested_product_pk
        )
    )
    excludes_category = Exists(
        _in_category_subtree(
            ProductCategory.objects.filter(
                excluded_from_promotions=OuterRef("pk")
            ),
            prefix,
        )
    )

    promotions = (
        live_offer_promotions()
        .filter(
            Q(target_scope=TargetScope.PRODUCTS) & includes_product
            | Q(target_scope=TargetScope.CATEGORIES) & includes_category
        )
        .filter(~excludes_product & ~excludes_category)
    )
    return Exists(promotions)


def offer_kind_expression(prefix: str = "") -> Case:
    """SQL ``MARKDOWN`` / ``PROMOTION`` / ``NULL`` for a product row."""

    whens: list[When] = [
        When(
            Q(**{f"{prefix}discount_percent__gt": 0}),
            then=Value(OfferKind.MARKDOWN),
        )
    ]
    # Plan AND merchant toggle: with promotions off the cart engine
    # grants nothing, so advertising an offer would be a lie.
    if PromotionEngine.is_enabled():
        whens.append(
            When(
                covered_by_live_promotion(prefix),
                then=Value(OfferKind.PROMOTION),
            )
        )
    return Case(
        *whens,
        default=Value(None),
        output_field=CharField(null=True),
    )


def any_order_wide(promotion_ids: Iterable[int]) -> bool:
    """Whether one of the promotions covers the whole order, so a change to
    it can move the price of every product. Like ``scope_product_ids`` it
    ignores the conditions and liveness, which may be mid-edit."""
    return Promotion.objects.filter(
        pk__in=list(promotion_ids), target_scope=TargetScope.ORDER
    ).exists()


def scope_category_ids(promotion_ids: Iterable[int]) -> list[int]:
    """The categories the given promotions name, and those below them."""
    return list(
        ProductCategory.objects.filter(promotions__in=list(promotion_ids))
        .get_descendants(include_self=True)
        .values_list("pk", flat=True)
    )


def scope_product_ids(promotion_ids: Iterable[int]) -> set[int]:
    """Products the given promotions name, directly or by category.

    The superset whose on-offer status a change to those promotions can
    move: it deliberately ignores ``target_scope``, the exclusions and
    liveness, because the reindex it feeds is idempotent and the
    promotion may be mid-edit (scope just switched, exclusion just
    removed). Soft-deleted products are included; the indexer drops
    their documents.
    """

    ids = list(promotion_ids)
    if not ids:
        return set()
    # Two reads by index. One with an OR over both goes through the whole
    # catalogue, in the request that edits a promotion's scope too.
    named = Promotion.products.through.objects.filter(
        promotion_id__in=ids
    ).values_list("product_id", flat=True)
    in_a_category = (
        Product._base_manager.filter(category_id__in=scope_category_ids(ids))
        .order_by()
        .values_list("pk", flat=True)
    )
    return {*named, *in_a_category}
