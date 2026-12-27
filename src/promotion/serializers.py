"""Public read-only serializers for the storefront's offers page.

WRITE-SIDE NOTE: promotions are authored in the Django admin, so there
is no write serializer here on purpose. This module exists only to
publish what a shopper is allowed to know.

What must never appear in this payload:

* ``usage_limit_total`` — publishing how many redemptions are left
  invites a race and tells competitors the budget of a campaign.
* ``PromotionCode.assigned_to`` / ``assigned_to_email`` — a personal
  coupon's owner. ``PromotionQuerySet.publicly_listable`` already
  excludes personal codes; the filter in ``get_code`` is the second
  line of defence, so a future queryset change cannot leak one.
* ``priority`` and the exclusion M2Ms — internal engine mechanics with
  no shopper meaning, and the exclusion lists would leak catalogue
  structure.

What deliberately IS published, because withholding it would make the
page misleading rather than safe: ``min_subtotal`` (the shopper cannot
act on the offer without it), ``max_discount_amount`` (hiding the cap
overstates the benefit), ``exclude_discounted_products`` and
``min_quantity`` (ordinary retail fine print), ``usage_limit_per_customer``
(the response is everybody's, so it cannot leave the offer out for who has
used theirs, and the checkout refuses them), and ``ends_at``.

Every ``SerializerMethodField`` carries an ``@extend_schema_field``:
the Nuxt client generates its TypeScript types AND its Zod validators
from this schema, and an unannotated method field lands as an untyped
``any``, which means the storefront proxy silently stops validating it.
"""

from __future__ import annotations

from decimal import Decimal

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from product.serializers.per_unit import PricePerUnitSerializer
from promotion.enum import (
    ProductOfferStanding,
    ProductPromotionRelation,
    PromotionTrigger,
)
from promotion.models import Promotion, PromotionCode

# A reward or eligibility pool bigger than this is a catalogue-wide
# promotion; listing every item would bloat the payload for no gain, so
# the page shows the first few and links to the category instead.
REWARD_PREVIEW_LIMIT = 12


def _translated(serializer, obj, field: str, default: str = "") -> str:
    """One translatable field, in the language the CALLER asked for.

    Every `get_name`/`get_description` on this module used to read
    `safe_translation_getter(field, any_language=True)` with no
    language, which resolves against whatever parler has ACTIVE — the
    site default on an API request, always. So `/offers` and the
    product page's offer panel answered in the store's default language
    whatever locale the shopper was reading, and the demo store's
    English homepage carried four Greek offer cards while a correct
    English translation sat in the database unused. Found 2026-09-20;
    the rows had been bilingual the whole time.

    `any_language=True` stays as the fallback so a promotion somebody
    has not translated yet still shows its name rather than an empty
    card.

    The language comes from the serializer CONTEXT when the caller
    names one (`?languageCode=`), so an explicit parameter selects the
    content it names whatever language the request is answered in.
    Without it, `language_code=None` reads the active language — the
    request's (`core.middleware.locale.RequestLanguageMiddleware`).
    """
    return (
        obj.safe_translation_getter(
            field,
            language_code=serializer.context.get("language_code"),
            any_language=True,
        )
        or default
    )


class PromotionProductRefSerializer(serializers.Serializer):
    """The minimum a storefront product card needs to render."""

    id = serializers.IntegerField(read_only=True)
    name = serializers.SerializerMethodField()
    slug = serializers.CharField(read_only=True)
    main_image_path = serializers.CharField(read_only=True)

    @extend_schema_field(serializers.CharField())
    def get_name(self, obj) -> str:
        return _translated(self, obj, "name", default=obj.slug)


class PromotionCategoryRefSerializer(serializers.Serializer):
    """Enough to link a promotion at its category listing page."""

    id = serializers.IntegerField(read_only=True)
    slug = serializers.CharField(read_only=True)
    name = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField())
    def get_name(self, obj) -> str:
        return _translated(self, obj, "name", default=obj.slug)


def _sellable(products) -> list:
    """The products a shopper could actually buy, from a prefetched set.

    An offer that names a product nobody can add to a cart is an advert
    for a dead end. The demo store made it visible: `/offers` listed
    four chargers by their Greek names on the English page, which looked
    like a translation bug and was not — they are `active=False`
    leftovers from an earlier seed, and an inactive row never gained an
    English translation because nothing translates what nothing shows.

    Filtered in PYTHON, not with a queryset filter: the view prefetches
    `products__translations` and `get_products__translations`, so the
    rows are already in memory and a `.filter()` here would throw that
    away and issue a query per promotion.
    """
    return [product for product in products if product.is_purchasable]


class PublicPromotionSerializer(serializers.ModelSerializer):
    """One live, publicly-advertisable promotion."""

    name = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    code = serializers.SerializerMethodField()
    min_subtotal = serializers.SerializerMethodField()
    max_discount_amount = serializers.SerializerMethodField()
    reward_products = serializers.SerializerMethodField()
    eligible_products = serializers.SerializerMethodField()
    eligible_product_count = serializers.SerializerMethodField()
    eligible_categories = serializers.SerializerMethodField()

    class Meta:
        model = Promotion
        fields = (
            "id",
            "name",
            "description",
            "trigger",
            "benefit_type",
            "benefit_value",
            "target_scope",
            "code",
            "min_subtotal",
            "max_discount_amount",
            "min_quantity",
            "buy_quantity",
            "get_quantity",
            "get_discount_percent",
            "exclude_discounted_products",
            "first_order_only",
            "usage_limit_per_customer",
            "stackable",
            "ends_at",
            "reward_products",
            "eligible_products",
            "eligible_product_count",
            "eligible_categories",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.CharField())
    def get_name(self, obj: Promotion) -> str:
        return _translated(self, obj, "name")

    @extend_schema_field(serializers.CharField())
    def get_description(self, obj: Promotion) -> str:
        return _translated(self, obj, "description")

    @extend_schema_field(
        serializers.CharField(
            allow_null=True,
            help_text=(
                "The coupon code to enter at checkout. Null for an "
                "AUTOMATIC promotion, which needs no code."
            ),
        )
    )
    def get_code(self, obj: Promotion) -> str | None:
        """The one code a shopper may be told about, or ``None``.

        ``publishable_codes`` is attached by the view's prefetch so this
        never queries per row. An automatic promotion may hold codes left
        from when it was a coupon; the checkout refuses them.
        """
        if obj.trigger != PromotionTrigger.CODE:
            return None
        codes = getattr(obj, "publishable_codes", None)
        if codes is None:
            code = (
                PromotionCode.objects.publishable()
                .filter(promotion=obj)
                .order_by("created_at", "pk")
                .first()
            )
            return code.code if code is not None else None
        return codes[0].code if codes else None

    # NULLABILITY IS LOAD-BEARING on both money fields below. The
    # storefront proxy validates this payload with a Zod schema
    # generated from the OpenAPI document, so a field that can be null
    # but is not declared nullable makes the proxy REJECT every offer
    # without a threshold — which is most of them. ``OpenApiTypes.DECIMAL``
    # alone does not carry nullability, hence the explicit field.
    #
    # They return a raw ``Decimal`` rather than a string because the
    # project sets ``COERCE_DECIMAL_TO_STRING: False``, so every other
    # money field on the API (``Cart.promotion_discount`` and friends)
    # renders as a JSON number.
    @extend_schema_field(
        serializers.DecimalField(
            max_digits=11,
            decimal_places=2,
            allow_null=True,
            help_text="Cart items total (incl. VAT) the offer requires.",
        )
    )
    def get_min_subtotal(self, obj: Promotion) -> Decimal | None:
        return obj.min_subtotal.amount if obj.min_subtotal is not None else None

    @extend_schema_field(
        serializers.DecimalField(
            max_digits=11,
            decimal_places=2,
            allow_null=True,
            help_text="Ceiling on a single application's discount.",
        )
    )
    def get_max_discount_amount(self, obj: Promotion) -> Decimal | None:
        amount = getattr(obj, "max_discount_amount", None)
        return amount.amount if amount is not None else None

    @extend_schema_field(PromotionProductRefSerializer(many=True))
    def get_reward_products(self, obj: Promotion) -> list:
        """The gift (FREE_GIFT) or the discounted units (BXGY).

        Empty for the other benefit types, and empty for a BXGY whose
        reward pool is "the same products as the buy side" — the model's
        documented meaning for an empty ``get_products``.
        """
        products = _sellable(obj.get_products.all())[:REWARD_PREVIEW_LIMIT]
        return list(
            PromotionProductRefSerializer(
                products, many=True, context=self.context
            ).data
        )

    @extend_schema_field(PromotionProductRefSerializer(many=True))
    def get_eligible_products(self, obj: Promotion) -> list:
        products = _sellable(obj.products.all())[:REWARD_PREVIEW_LIMIT]
        return list(
            PromotionProductRefSerializer(
                products, many=True, context=self.context
            ).data
        )

    @extend_schema_field(serializers.IntegerField())
    def get_eligible_product_count(self, obj: Promotion) -> int:
        """Total, not the truncated preview — the page needs it to decide
        whether to render a "see all" link.

        Counts what `get_eligible_products` would list, so "and 3 more"
        cannot promise rows the page would never show.
        """
        return len(_sellable(obj.products.all()))

    @extend_schema_field(PromotionCategoryRefSerializer(many=True))
    def get_eligible_categories(self, obj: Promotion) -> list:
        return list(
            PromotionCategoryRefSerializer(
                obj.categories.all(), many=True, context=self.context
            ).data
        )


class ProductPromotionSerializer(PublicPromotionSerializer):
    """A public offer, plus why it is relevant to one product.

    Everything the ``/offers`` card renders, so the storefront has ONE
    offer shape and one headline/conditions formatter across the offers
    page, the product panel and the checkout picker — plus ``relation``,
    which the product panel needs to phrase the claim ("this product is
    20% off" vs "buy two and this one is your gift").
    """

    relation = serializers.SerializerMethodField()
    standing = serializers.ChoiceField(
        source="_offer_of_one_piece.standing",
        choices=ProductOfferStanding.choices,
        read_only=True,
        help_text=_(
            "What the offer is for one piece of this product in a cart of "
            "its own, and so what a client may say of it. PRICE: that cart "
            "gets it, and ``price`` says what the piece costs. OUTDONE: "
            "another offer gives that cart as much or more, and the checkout "
            "refuses this one. UNAVAILABLE: the product cannot be bought now. "
            "TERMS: it asks for more than one piece, takes nothing off one, or "
            "is no price of a product. Only with TERMS may a client say the offer's own "
            "percentage, amount or name, which can claim one."
        ),
    )
    valid_until = serializers.DateTimeField(
        source="_offer_of_one_piece.valid_until",
        allow_null=True,
        read_only=True,
        help_text=_(
            "When the first of the promotions this row rests on ends, so a "
            "copy of the row is not shown from then on: its own "
            "(``endsAt``), or another one its cart gets, which may be in "
            "the product's price and have no row. Null when none has an end."
        ),
    )
    price = serializers.DecimalField(
        source="_offer_of_one_piece.price.price",
        max_digits=11,
        decimal_places=2,
        allow_null=True,
        read_only=True,
        help_text=_(
            "What a consumer pays for one piece in a cart of its own with "
            "this offer, VAT included. Null unless ``standing`` is PRICE. A "
            "client that shows a shopper a wholesale price leaves this price "
            "and the three fields about it out: the response is the same for "
            "everybody."
        ),
    )
    prior_price = serializers.DecimalField(
        source="_offer_of_one_piece.price.prior_price",
        max_digits=11,
        decimal_places=2,
        allow_null=True,
        read_only=True,
        help_text=_(
            "The lowest price everybody could pay in the 30 days on sale "
            "before the reduction began (Directive 98/6/EC, art. 6a), to strike "
            "through beside ``price``. Null when no reduction may be "
            "announced: the row then says neither a percentage nor an amount "
            "off."
        ),
    )
    announced_discount_percent = serializers.IntegerField(
        source="_offer_of_one_piece.price.announced_discount_percent",
        allow_null=True,
        read_only=True,
        help_text=_(
            "Whole percent between ``priorPrice`` and ``price``, rounded "
            "down. Null whenever ``priorPrice`` is."
        ),
    )
    price_per_unit = PricePerUnitSerializer(
        source="_offer_of_one_piece.price.per_unit",
        allow_null=True,
        read_only=True,
    )

    class Meta(PublicPromotionSerializer.Meta):
        fields = (
            *PublicPromotionSerializer.Meta.fields,
            "relation",
            "standing",
            "valid_until",
            "price",
            "prior_price",
            "announced_discount_percent",
            "price_per_unit",
        )
        read_only_fields = fields

    @extend_schema_field(
        serializers.ChoiceField(
            choices=ProductPromotionRelation.choices,
            help_text=(
                "Why this offer is shown on the product: PRODUCT (the "
                "promotion names it), REWARD (the shopper receives it), "
                "CATEGORY (its category is targeted), ORDER (store-wide)."
            ),
        )
    )
    def get_relation(self, obj: Promotion) -> str:
        """Attached per (promotion, product) pair by the view.

        Defaults to ORDER rather than raising: a missing attribute can
        only mean the row was serialized outside the product view, and
        a store-wide claim is the one reading that is true of every
        product.
        """
        return str(
            getattr(obj, "_product_relation", ProductPromotionRelation.ORDER)
        )


class CartCouponSerializer(serializers.Serializer):
    """One coupon the checkout picker offers, with its verdict.

    The offer itself is NESTED rather than flattened: the storefront
    renders the same card here, on ``/offers`` and on the product page,
    so sharing the exact ``PublicPromotion`` shape is what lets one
    component and one headline formatter serve all three. The five
    fields beside it are the only cart-dependent part.

    ``code`` is its own field, not the promotion's: a promotion can
    carry many codes, and a personal coupon carries one that
    ``PublicPromotionSerializer.get_code`` deliberately refuses to
    publish. The picker is about a specific code.
    """

    promotion = PublicPromotionSerializer(read_only=True)
    code = serializers.CharField(
        source="code.code",
        read_only=True,
        help_text=_("The coupon code to apply."),
    )
    personal = serializers.BooleanField(
        source="code.is_personal",
        read_only=True,
        help_text=_(
            "Whether the code is reserved for this customer (assigned to "
            "their account or email) rather than offered to everyone."
        ),
    )
    eligible = serializers.BooleanField(
        read_only=True,
        help_text=_(
            "Whether applying this code to the cart as it stands would "
            "succeed. False rows carry a machine-readable reason."
        ),
    )
    reason = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text=_(
            "Why the code is refused, from the ACP discount vocabulary "
            "(discount_code_expired, discount_code_minimum_not_met, …). "
            "Null when the code is eligible."
        ),
    )
    discount_amount = serializers.SerializerMethodField()
    free_shipping = serializers.BooleanField(
        read_only=True,
        help_text=_(
            "Whether applying this code would waive the shipping cost. "
            "False when an automatic promotion already waives it — the "
            "code adds nothing there."
        ),
    )
    applied = serializers.BooleanField(
        read_only=True,
        help_text=_("Whether this code is the one currently on the cart."),
    )

    @extend_schema_field(
        serializers.DecimalField(
            max_digits=11,
            decimal_places=2,
            help_text=(
                "What applying this code would take off the cart RIGHT "
                "NOW, after stacking is resolved against the automatic "
                "promotions. 0 is a legitimate answer for an eligible "
                "code whose products are not in the cart, or one a "
                "better automatic offer outranks."
            ),
        )
    )
    def get_discount_amount(self, obj) -> Decimal:
        return obj.amount.amount
