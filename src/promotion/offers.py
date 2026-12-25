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

from django.db.models import (
    Case,
    CharField,
    Exists,
    OuterRef,
    Q,
    Value,
    When,
)

from product.models.category import ProductCategory
from product.models.product import Product
from promotion.engine.evaluation import PromotionEngine
from promotion.engine.scope import attach_category_scopes
from promotion.engine.stacking import can_displace
from promotion.enum import (
    BenefitType,
    OfferKind,
    PromotionTrigger,
    TargetScope,
)
from promotion.models import Promotion

#: What makes a promotion an offer on products, live or not.
_ON_PRODUCTS = Q(
    trigger=PromotionTrigger.AUTOMATIC,
    target_scope__in=(TargetScope.PRODUCTS, TargetScope.CATEGORIES),
)

#: A percentage off the whole order with no ceiling: every unit of every
#: product costs that much less, in a cart that gets it.
_OFF_EVERY_UNIT = Q(
    Q(max_discount_amount__isnull=True) | Q(max_discount_amount=0),
    trigger=PromotionTrigger.AUTOMATIC,
    target_scope=TargetScope.ORDER,
    benefit_type=BenefitType.PERCENTAGE,
)

#: What makes it lower a product's price in itself, live or not
#: (``price_reducing_promotions``).
_UNCONDITIONAL = Q(
    min_quantity__isnull=True,
    min_subtotal__isnull=True,
    first_order_only=False,
    usage_limit_per_customer__isnull=True,
)
REDUCES_PRICE = (
    _ON_PRODUCTS
    & Q(benefit_type__in=(BenefitType.PERCENTAGE, BenefitType.FIXED_AMOUNT))
    | _OFF_EVERY_UNIT
) & _UNCONDITIONAL

#: The automatic promotions that compete for a cart: the ones
#: ``PromotionEngine.classify`` hands to ``resolve_stacking``. Free shipping
#: and a free gift are given beside whatever wins.
_COMPETES = Q(trigger=PromotionTrigger.AUTOMATIC) & ~Q(
    benefit_type__in=(BenefitType.FREE_SHIPPING, BenefitType.FREE_GIFT)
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

    A percentage or fixed amount off products or categories, or a
    percentage off the whole order, with no minimum quantity, no minimum
    subtotal, no first-order restriction and no per-customer limit. A
    conditional promotion (and a buy-X-get-Y or gift) is a deal on a
    basket, not a price the product is offered at, so it neither moves the
    price a listing shows nor is a reduction to announce.

    A fixed amount off the order, or a percentage of it with a ceiling, is
    given once however many products the order holds, so no product's price
    may promise it. Nor may it promise a percentage another promotion can
    displace: ``load_price_reducing_promotions`` leaves that out.
    """
    return _advertised().filter(REDUCES_PRICE)


def load_price_reducing_promotions() -> list[Promotion]:
    """``price_reducing_promotions`` ready for ``PromotionEngine``.

    Empty while promotions are off (plan or merchant toggle): the cart
    engine then grants nothing, so no price may reflect one. Scope
    relations and category subtrees are loaded once, so pricing many
    products against the result costs no further queries.

    An order-wide percentage is left out while another live automatic
    promotion can displace it (``can_displace``): the shopper who puts this
    product in a cart with one the other promotion covers would pay more
    than its page said.
    """

    if not PromotionEngine.is_enabled():
        return []
    promotions = list(
        price_reducing_promotions().with_scope_relations().order_by("pk")
    )
    if any(_covers_the_order(promotion) for promotion in promotions):
        rivals = list(_advertised().filter(_COMPETES))
        promotions = [
            promotion
            for promotion in promotions
            if not _covers_the_order(promotion)
            or not any(
                can_displace(promotion, rival)
                for rival in rivals
                if rival.pk != promotion.pk
            )
        ]
    attach_category_scopes(promotions)
    return promotions


def _covers_the_order(promotion: Promotion) -> bool:
    return promotion.target_scope == TargetScope.ORDER


def _live_order_wide_prices():
    return _advertised().filter(_OFF_EVERY_UNIT & _UNCONDITIONAL)


def changes_prices_when_on(promotion: Promotion) -> bool:
    """Whether switching the saved *promotion* on can move the prices
    shoppers see: it lowers them itself, or an order-wide percentage stops
    counting because of it."""
    saved = Promotion.objects.filter(pk=promotion.pk)
    if saved.filter(REDUCES_PRICE).exists():
        return True
    return saved.filter(_COMPETES).exists() and any(
        can_displace(order_wide, promotion)
        for order_wide in _live_order_wide_prices().exclude(pk=promotion.pk)
    )


def _in_category_subtree(categories, prefix: str, depth: int):
    """Narrow ``categories`` to the ones that contain the product's category.

    MPTT: a category contains another when it shares its tree and its
    ``lft``/``rght`` range spans the other's. ``depth`` is how many
    subquery levels sit between ``categories`` and the product row.
    """

    def ref(field: str):
        outer = OuterRef(f"{prefix}category__{field}")
        for _level in range(depth - 1):
            outer = OuterRef(outer)
        return outer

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
            depth=2,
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
            depth=2,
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
    """Whether one of the promotions covers the whole order. Like
    ``scope_product_ids`` it ignores the conditions and liveness, which may
    be mid-edit."""
    return Promotion.objects.filter(
        pk__in=list(promotion_ids), target_scope=TargetScope.ORDER
    ).exists()


def may_move_every_price(promotion_ids: Iterable[int]) -> bool:
    """Whether a change to the given promotions can move the price of every
    product: one of them covers the whole order, or an order-wide percentage
    is live, which another promotion makes count or not."""
    return any_order_wide(promotion_ids) or _live_order_wide_prices().exists()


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
    in_scope_category = Exists(
        _in_category_subtree(
            ProductCategory.objects.filter(promotions__in=ids),
            "",
            depth=1,
        )
    )
    return set(
        Product._base_manager.filter(Q(promotions__in=ids) | in_scope_category)
        .order_by()
        .values_list("pk", flat=True)
        .distinct()
    )
