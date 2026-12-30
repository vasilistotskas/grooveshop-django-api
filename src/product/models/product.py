from __future__ import annotations

import uuid
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.contrib import admin
from django.contrib.postgres.indexes import BTreeIndex
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models import Avg
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from djmoney.models.fields import MoneyField
from djmoney.money import Money
from measurement.measures import Distance, Weight
from mptt.fields import TreeForeignKey
from simple_history.models import HistoricalRecords

from core.fields.measurement import MeasurementField
from core.measurement import DistanceUnits, WeightUnits
from core.models import (
    MetaDataModel,
    SoftDeleteModel,
    TimeStampMixinModel,
    TranslatableModel,
    UUIDModel,
)
from core.utils.generators import SlugifyConfig, unique_slugify
from core.weight import zero_weight
from product.enum.stock import StockState
from product.enum.unit import NetQuantityUnit
from product.managers.image import ORDERED_IMAGES
from product.managers.product import ProductManager
from product.models.image import ProductImage
from product.models.manufacturer import Manufacturer
from product.pricing.evaluation import (
    announced_discount_percent as _announced_discount_percent,
)
from product.pricing.per_unit import PricePerUnit, price_per_unit
from product.validators import validate_gtin, validate_net_quantity
from tag.models.tagged_item import TaggedModel
from tenant.staff_actors import (
    StaffActor,
    StaffRef,
    history_user_getter,
    history_user_setter,
)
lazy from order.models.item import OrderItem
lazy from order.models.stock_log import StockLog
lazy from product import news
lazy from product.managers.highlight import ProductHighlightManager
lazy from product.managers.review import ProductReviewManager
lazy from product.models.favourite import ProductFavourite
lazy from product.models.offer_spell import ProductOfferSpell
lazy from product.models.price_spell import ProductPriceSpell
lazy from product.models.product_attribute import ProductAttribute
lazy from product.models.translation import ProductTranslation
lazy from product.pricing import service

DISCOUNT_PERCENT_MIN = Decimal("0.0")
DISCOUNT_PERCENT_MAX = Decimal("100.0")

TWO_PLACES = Decimal("0.01")

#: Columns ``product.pricing.service`` owns: they follow from the price,
#: the markdown, the VAT rate and the live promotions, never from input.
PRICING_DERIVED_FIELDS = (
    "effective_price",
    "prior_price",
    "reduction_started_at",
    "priced_at",
)

#: What shoppers saw last of a product that is off sale: ``product.news``
#: owns them, as ``product.pricing.service`` does the ones above.
OFF_SALE_FIELDS = ("off_sale_price", "off_sale_own_price", "off_sale_stock")


#: The columns of a product that only the store OWNER may read or write
#: (``product.manage_cost_price``). It stays out of the history table, which
#: the admin's history page shows to anyone who can change the product.
COST_PRICE_FIELDS = ("cost_price", "cost_price_currency")
COST_PRICE_PERMISSION = "product.manage_cost_price"

#: What a pack holds, for its price per unit. One says nothing alone.
NET_QUANTITY_FIELDS = ("net_quantity", "net_quantity_unit")


def net_quantity_problem(
    quantity: Decimal | None, unit: str
) -> tuple[str, StrOrPromise] | None:
    """The field left empty beside the other, and what to say of it."""
    if quantity is not None and not unit:
        return "net_quantity_unit", _("Choose the unit of the quantity.")
    if unit and quantity is None:
        return "net_quantity", _("Fill in how much of the unit it holds.")
    return None


def _quantize_cents(value: Decimal) -> Decimal:
    """Round a monetary amount to whole cents (2dp, ROUND_HALF_UP — the
    AADE convention, see ``src/order/accounting/mydata/builder.py``).

    Percentage-derived amounts (VAT, discount) carry sub-cent precision
    (e.g. 16.12 × 24% = 3.8688). Left unquantized they leak into
    ``CartItem.price_at_add`` comparisons, cart totals and order metadata
    snapshots, while the DB ``numeric(11,2)`` columns round independently
    on insert — producing phantom "price drift" between in-memory and
    persisted values.
    """
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


class Product(
    SoftDeleteModel,
    TranslatableModel,
    TimeStampMixinModel,
    UUIDModel,
    MetaDataModel,
    TaggedModel,
):
    id = models.BigAutoField(primary_key=True)
    sku = models.CharField(
        _("SKU"), unique=True, max_length=100, default=uuid.uuid4
    )
    # The id another system gives this product (a catalogue import's
    # "woo:123"), for rows that have no SKU of ours. Empty is stored as
    # NULL so that any number of products can have none while a given
    # value stays unique. Not part of the API.
    external_reference = models.CharField(
        _("External reference"),
        max_length=255,
        null=True,
        blank=True,
        unique=True,
        help_text=_(
            "The product's id in another system, used to match it when a "
            "catalogue file is imported. Leave empty if it has none."
        ),
    )
    # The manufacturer's identifiers, which Google Merchant Center asks
    # for. Never derived from ``sku``: that is the store's own code, and a
    # made-up identifier gets the whole feed disapproved.
    gtin = models.CharField(
        _("GTIN"),
        max_length=14,
        blank=True,
        default="",
        db_default="",
        validators=[validate_gtin],
        help_text=_(
            "The number printed under the product's barcode (EAN, UPC "
            "or ISBN): 8, 12, 13 or 14 digits. Google Merchant Center "
            "uses it to recognise the product. Leave empty if the "
            "product has none."
        ),
    )
    mpn = models.CharField(
        _("MPN"),
        max_length=70,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The manufacturer's part number, as the manufacturer prints "
            "it. Use it for a product without a barcode. Your own product "
            "code (SKU) is not an MPN unless you make the product. "
            "Leave empty if the product has none."
        ),
    )
    has_no_identifiers = models.BooleanField(
        _("This product has no barcode or manufacturer part number"),
        default=False,
        db_default=False,
        help_text=_("Leave unchecked if you do not know the numbers yet."),
    )
    category = TreeForeignKey(
        "product.ProductCategory",
        on_delete=models.SET_NULL,
        related_name="products",
        null=True,
        blank=True,
        verbose_name=_("Category"),
    )
    variant_group = models.ForeignKey(
        "product.ProductVariantGroup",
        on_delete=models.SET_NULL,
        related_name="variants",
        null=True,
        blank=True,
        help_text=_(
            "Links this product to its sibling variations (e.g. the same item "
            "in other colours). Members share variant selectors on the storefront."
        ),
        verbose_name=_("Variant Group"),
    )
    brand = models.ForeignKey(
        "product.Brand",
        on_delete=models.SET_NULL,
        related_name="products",
        null=True,
        blank=True,
        verbose_name=_("Brand"),
    )
    manufacturer = models.ForeignKey(
        "product.Manufacturer",
        on_delete=models.PROTECT,
        related_name="products",
        null=True,
        blank=True,
        verbose_name=_("Manufacturer"),
        help_text=_("Leave empty to use the manufacturer of the brand."),
    )
    slug = models.SlugField(_("Slug"), max_length=255, unique=True)
    price = MoneyField(
        _("Price without VAT"),
        max_digits=11,
        decimal_places=2,
        default=0,
    )
    cost_price = MoneyField(
        _("Cost price"),
        max_digits=11,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=_(
            "What one unit costs the store, net of VAT. Copied onto each "
            "order line when it is sold, so a later edit never changes a "
            "past sale. Empty means unknown: the profit report lists such "
            "sales as having no cost, it never counts them as free."
        ),
    )
    active = models.BooleanField(_("Active"), default=True)
    stock = models.PositiveIntegerField(_("Stock"), default=0)
    low_stock_threshold = models.PositiveIntegerField(
        _("Low Stock Threshold"),
        default=10,
        help_text=_(
            "Stock level at or below which admins get a low-stock alert. Set to 0 to disable alerts for this product."
        ),
    )
    low_stock_alert_sent = models.BooleanField(
        _("Low Stock Alert Sent"),
        default=False,
        help_text=_(
            "Internal flag — prevents duplicate alerts. Automatically cleared when stock rises above the threshold."
        ),
    )
    price_drop_alerts_enabled = models.BooleanField(
        _("Price-drop Alerts Enabled"),
        default=False,
        help_text=_(
            "When enabled, customers can subscribe to a one-time email when "
            "this product's price drops below a target. Disabled by default — "
            "admins opt products in per SKU."
        ),
    )
    discount_percent = models.DecimalField(
        _("Discount Percent"),
        max_digits=11,
        decimal_places=2,
        default=Decimal("0.0"),
    )
    effective_price = models.DecimalField(
        _("Effective Price"),
        max_digits=11,
        decimal_places=2,
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "Gross unit price a consumer pays now: price plus VAT, minus "
            "the markdown and any unconditional automatic promotion. "
            "Maintained automatically, never edited."
        ),
    )
    prior_price = models.DecimalField(
        _("Prior Price"),
        max_digits=11,
        decimal_places=2,
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "EU Omnibus reference: the lowest gross price of the 30 days "
            "on sale before the current reduction started, frozen at its "
            "start. "
            "Empty when no reduction may be announced."
        ),
    )
    reduction_started_at = models.DateTimeField(
        _("Reduction Started At"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the reduction in force began; empty when the product "
            "is not reduced."
        ),
    )
    priced_at = models.DateTimeField(
        _("Priced At"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "Until when the price records are complete for the price, the "
            "discount, the VAT and the category the product has now."
        ),
    )
    off_sale_price = models.DecimalField(
        _("Price When Last On Sale"),
        max_digits=11,
        decimal_places=2,
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "What a customer paid as the product went off sale, promotions "
            "included. Empty while it is on sale."
        ),
    )
    off_sale_own_price = models.DecimalField(
        _("Own Price When Last On Sale"),
        max_digits=11,
        decimal_places=2,
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "The product's price with VAT as it went off sale, without "
            "promotions. Empty while it is on sale."
        ),
    )
    off_sale_stock = models.PositiveIntegerField(
        _("Stock When Last On Sale"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "The stock as the product went off sale. Empty while it is on sale."
        ),
    )
    # NOT NULL and protected from deletion: a product without a rate would be
    # priced, snapshotted and invoiced at 0%.
    vat = models.ForeignKey(
        "vat.Vat",
        related_name="products",
        on_delete=models.PROTECT,
        verbose_name=_("VAT"),
    )
    view_count = models.PositiveBigIntegerField(_("View Count"), default=0)
    click_score = models.PositiveIntegerField(
        _("Click Score"),
        # db_default (not default): the DB-level DEFAULT survives the
        # migration, so old pods still INSERTing without this column
        # during the rollout window don't violate NOT NULL - the
        # checkout path writes product history rows on every sale.
        db_default=0,
        editable=False,
        help_text=(
            "Search click-through ranking signal - trailing-window click "
            "count refreshed by search.tasks.update_click_scores"
        ),
    )
    weight = MeasurementField(
        # Lazy translation, NOT ``str(_("Weight"))``: forcing the
        # string at module-import time bakes the locale-resolved
        # value ("Βάρος" on a dev machine with Greek active, "Weight"
        # on CI with English active) into ``makemigrations`` output,
        # so the two environments fight forever — every CI run sees
        # the model as "changed" relative to the last migration and
        # demands a new one. Keeping the lazy proxy lets Django
        # serialise as ``gettext_lazy('Weight')``, which is
        # locale-independent in the migration file and resolves at
        # render time per active locale.
        _("Weight"),
        measurement=Weight,
        unit_choices=WeightUnits.CHOICES,
        default=zero_weight,
    )
    # Parcel size, one field per axis. Nullable on purpose: a product
    # with no dimensions is valid, and ``shipping_boxnow.packing`` falls
    # back to the checkout's compartment size for an order that holds
    # one. Stored in metres (the library's standard unit), shown in cm.
    length = MeasurementField(
        _("Length"),
        measurement=Distance,
        unit_choices=DistanceUnits.CHOICES,
        null=True,
        blank=True,
    )
    width = MeasurementField(
        _("Width"),
        measurement=Distance,
        unit_choices=DistanceUnits.CHOICES,
        null=True,
        blank=True,
    )
    height = MeasurementField(
        _("Height"),
        measurement=Distance,
        unit_choices=DistanceUnits.CHOICES,
        null=True,
        blank=True,
    )
    # What the pack says it holds. Never derived from ``weight``, which is
    # the parcel's: the packaging included, and in kilograms for a liquid.
    net_quantity = models.DecimalField(
        _("Net quantity"),
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[validate_net_quantity],
        help_text=_(
            "The quantity written on the pack, without the packaging: 750 "
            "for a bottle of 750 ml. This is not the weight used for "
            "shipping. For food in liquid, write the drained weight. Leave "
            "it empty for a single item, such as a mug."
        ),
    )
    net_quantity_unit = models.CharField(
        _("Unit of the net quantity"),
        max_length=8,
        choices=NetQuantityUnit.choices,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "Grams and kilograms give a price per kilogram, millilitres "
            "and litres a price per litre."
        ),
    )
    changed_by_id = models.BigIntegerField(
        _("Changed By"),
        null=True,
        blank=True,
        help_text=_(
            "Staff member who last changed the product from the admin. Id of a platform staff account (public schema), not a store user. Read it through the matching accessor."
        ),
    )
    changed_by = StaffActor()
    history = HistoricalRecords(
        # A staff id, not a relation to the store's shoppers: see
        # ``tenant.staff_actors``.
        history_user_id_field=models.BigIntegerField(null=True),
        history_user_getter=history_user_getter,
        history_user_setter=history_user_setter,
        # Derived from price, markdown, VAT and promotions by
        # ``product.pricing.service``; the legal record of prices is
        # ``ProductPriceSpell``, not this table. What shoppers saw last is
        # bookkeeping of a return to sale (``product.news``).
        excluded_fields=(
            *PRICING_DERIVED_FIELDS,
            *OFF_SALE_FIELDS,
            *COST_PRICE_FIELDS,
        ),
    )

    points_coefficient = models.DecimalField(
        _("Points Coefficient"),
        max_digits=5,
        decimal_places=2,
        default=Decimal("1.0"),
        validators=[MinValueValidator(Decimal("0.0"))],
        help_text=_(
            "Multiplier for loyalty points calculation (0 = no calculated points)"
        ),
    )
    points = models.PositiveIntegerField(
        _("Bonus Points"),
        default=0,
        help_text=_("Fixed bonus points awarded on purchase"),
    )

    objects: ProductManager = ProductManager()
    #: The name and description in the current language, translated fields.
    name: str
    description: str
    feed_title: str | None
    #: What the next history row says of its save (simple-history).
    _change_reason: str
    images: RelatedManager[ProductImage]
    product_attributes: RelatedManager[ProductAttribute]
    favourited_by: RelatedManager[ProductFavourite]
    reviews: ProductReviewManager
    highlights: ProductHighlightManager
    offer_spells: RelatedManager[ProductOfferSpell]
    price_spells: RelatedManager[ProductPriceSpell]
    order_items: RelatedManager[OrderItem]
    stock_logs: RelatedManager[StockLog]
    translations: RelatedManager[ProductTranslation]
    #: Only on a row read with ``with_active_reserved_quantity()``.
    active_reserved_quantity: int
    #: The main image, resolved once by a serializer that was handed a row
    #: without the optimizers' prefetch.
    _prefetched_main_images: list[ProductImage]

    class Meta(MetaDataModel.Meta, TypedModelMeta):
        verbose_name = _("Product")
        verbose_name_plural = _("Products")
        ordering = ["-created_at"]
        # Store OWNER only (``tenant.role_scopes.OWNER_ONLY_PERMISSIONS``).
        permissions = [
            ("manage_cost_price", _("Can view and edit the cost price"))
        ]
        indexes = [
            *MetaDataModel.Meta.indexes,
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(
                fields=["price", "stock"], name="product_price_stock_ix"
            ),
            BTreeIndex(fields=["sku"], name="product_sku_ix"),
            BTreeIndex(fields=["slug"], name="product_slug_ix"),
            BTreeIndex(fields=["price"], name="product_price_ix"),
            BTreeIndex(fields=["stock"], name="product_stock_ix"),
            BTreeIndex(fields=["discount_percent"], name="product_discount_ix"),
            BTreeIndex(fields=["view_count"], name="product_view_count_ix"),
            BTreeIndex(fields=["weight"], name="product_weight_ix"),
            BTreeIndex(fields=["active"], name="product_active_ix"),
            BTreeIndex(fields=["category"], name="product_category_ix"),
            BTreeIndex(
                fields=["variant_group"], name="product_variant_group_ix"
            ),
            BTreeIndex(
                fields=["active", "price"], name="product_active_price_ix"
            ),
            BTreeIndex(
                fields=["points_coefficient"], name="product_points_coeff_ix"
            ),
        ]
        constraints = [
            # ``clean``, the API and the bulk action refuse this in words.
            models.CheckConstraint(
                condition=models.Q(has_no_identifiers=False)
                | models.Q(gtin="", mpn=""),
                name="product_no_identifiers_empty",
            ),
        ]

    def __str__(self):
        return self.safe_translation_getter("name", any_language=True) or ""

    def __repr__(self):
        name = self.safe_translation_getter("name", any_language=True) or ""
        return f"<Product: {name} ({self.sku})>"

    def save(self, *args, **kwargs):
        if not self.sku:
            self.sku = self.generate_unique_sku()

        # NULL, never "": a blank value would collide on the unique index.
        self.external_reference = self.external_reference or None

        if not self.slug:
            config = SlugifyConfig(
                instance=self,
                title_field="name",
            )
            self.slug = unique_slugify(config)

        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            # Read twice below: an iterator would be spent after the first.
            update_fields = kwargs["update_fields"] = list(update_fields)
        prices = service.touches_price(update_fields)
        if not (
            prices
            or news.touches_sale(update_fields)
            or service.crosses_zero(self, update_fields)
        ):
            super().save(*args, **kwargs)
            return
        with transaction.atomic():
            stored = service.stored_product(self)
            move = news.sale_move(self, stored, update_fields)
            news.keep_last_seen(self, stored, move)
            # The records say when shoppers could buy the product. A return is
            # told at the price recorded with it, so they catch up with the
            # promotions running now.
            plan = (
                service.plan_for_save(self, stored, update_fields)
                if prices
                or move
                or service.offer_moves(self, stored, update_fields)
                else None
            )
            if update_fields is not None:
                # A sale that takes the last unit stays a save of ``stock``
                # for the caches, unless what the page shows changed.
                shown = plan is not None and (
                    prices
                    or move
                    or stored is None
                    or plan.differs_from(stored)
                )
                kwargs["update_fields"] = [
                    *update_fields,
                    *(PRICING_DERIVED_FIELDS if shown else ()),
                    *(OFF_SALE_FIELDS if move else ()),
                ]
            super().save(*args, **kwargs)
            if plan is None:
                return
            service.record_spells([plan])
            service.tell_shoppers(plan, stored, move, update_fields)

    def clean_fields(self, exclude=None) -> None:
        """The cost price is judged here and not in ``clean``: a form leaves
        it out for whoever may not see it, and cannot show its refusal."""
        errors: dict[str, list[ValidationError]] = {}
        try:
            super().clean_fields(exclude=exclude)
        except ValidationError as error:
            errors = error.update_error_dict(errors)
        if (
            "cost_price" not in {*(exclude or ()), *errors}
            and self.cost_price is not None
            and self.cost_price.amount < 0
        ):
            errors["cost_price"] = [
                ValidationError(
                    _("Cost price cannot be negative."),
                    code="cost_price_negative",
                )
            ]
        if errors:
            raise ValidationError(errors)

    def clean(self):
        super().clean()
        if self.has_no_identifiers and (self.gtin or self.mpn):
            raise ValidationError(
                {
                    "has_no_identifiers": _(
                        "Clear the GTIN and MPN before you tick this box."
                    )
                }
            )
        if self.price.amount < 0:
            raise ValidationError(
                {
                    "price": ValidationError(
                        _("Price cannot be negative."), code="price_negative"
                    )
                }
            )
        if self.discount_percent > 0 >= self.price.amount:
            raise ValidationError(
                {
                    "discount_percent": _(
                        "Discount percent cannot be greater than 0 if price is 0."
                    )
                }
            )

        if (
            not DISCOUNT_PERCENT_MIN
            <= self.discount_percent
            <= DISCOUNT_PERCENT_MAX
        ):
            raise ValidationError(
                {
                    "discount_percent": _(
                        "Discount percent must be between 0 and 100."
                    )
                }
            )

        if self.stock < 0:
            raise ValidationError({"stock": _("Stock cannot be negative.")})

        if problem := net_quantity_problem(
            self.net_quantity, self.net_quantity_unit
        ):
            field, message = problem
            raise ValidationError({field: message})

    def generate_unique_sku(self) -> str:
        return str(uuid.uuid4())

    @property
    def is_purchasable(self) -> bool:
        """Whether a shopper may add it to a cart and check it out: active
        and not soft-deleted (deleting leaves ``active`` alone)."""
        return self.active and not self.is_deleted

    @property
    def is_offered(self) -> bool:
        """Whether a shopper could buy one now: purchasable and in stock.
        The price record counts a price only while this holds
        (``product.pricing``). Units held by other shoppers' checkouts are
        in stock until they are sold."""
        return self.is_purchasable and self.stock > 0

    @property
    def effective_manufacturer(self) -> Manufacturer | None:
        """The product's own manufacturer, else its brand's;
        ``ProductQuerySet.without_manufacturer`` is the same rule as a
        filter."""
        if self.manufacturer is not None:
            return self.manufacturer
        return self.brand.manufacturer if self.brand is not None else None

    @property
    def stock_state(self) -> StockState:
        """This row's ``StockState``; ``ProductQuerySet.by_stock_state``
        is the same rule as a filter."""
        if self.stock == 0:
            return StockState.OUT_OF_STOCK
        if self.stock <= self.low_stock_threshold:
            return StockState.LOW_STOCK
        return StockState.IN_STOCK

    @property
    def _history_user(self):
        return (
            None if self.changed_by_id is None else StaffRef(self.changed_by_id)
        )

    @_history_user.setter
    def _history_user(self, value):
        self.changed_by = value

    @property
    def discount_value(self) -> Money:
        """The markdown, taken off the NET price."""
        value = (self.price.amount * self.discount_percent) / 100
        return Money(_quantize_cents(value), settings.DEFAULT_CURRENCY)

    @property
    def offer_kind(self) -> str | None:
        """Why the product is on offer (``OfferKind``), or ``None``.

        Reads the ``with_offer_kind()`` annotation when the queryset
        carried it; a bare instance resolves itself with one query.
        """
        if "offer_kind_annotation" in self.__dict__:
            return self.__dict__["offer_kind_annotation"]
        return (
            type(self)
            .objects.filter(pk=self.pk)
            .with_offer_kind()
            .values_list("offer_kind_annotation", flat=True)
            .first()
        )

    @property
    def price_save_percent(self) -> Decimal:
        if self.price.amount > 0:
            return Decimal(
                (self.discount_value.amount / self.price.amount) * 100
            )
        return Decimal(0)

    @property
    def announced_discount_percent(self) -> int | None:
        """The whole percent a reduction may be announced as, or ``None``.

        Computed from ``prior_price`` (CJEU C-330/23), never from the
        undiscounted list price, and read from the stored columns so a
        list page costs nothing per row.
        """
        if "announced_discount_percent" in self.__dict__:
            return self.__dict__["announced_discount_percent"]

        return _announced_discount_percent(
            self.prior_price, self.effective_price
        )

    @announced_discount_percent.setter
    def announced_discount_percent(self, value):
        """Allow Django to set the annotation value."""
        self.__dict__["announced_discount_percent"] = value

    @property
    def announced_prior_price(self) -> Decimal | None:
        """The one old price a message or an email may name beside
        ``effective_price``: ``prior_price``, when a reduction may be
        announced (``docs/product-pricing.md``), else ``None``."""
        return self.prior_price if self.announced_discount_percent else None

    @property
    def price_per_unit(self) -> PricePerUnit | None:
        """What the price a shopper sees comes to per kilogram, litre,
        metre, wash, dose or piece, or ``None`` without a net quantity.

        The storefront shows ``final_price`` until ``effective_price`` is
        recorded, so this follows it."""
        shown = self.effective_price
        return self.price_per_unit_at(
            self.final_price.amount if shown is None else shown,
            self.prior_price,
        )

    def price_per_unit_at(
        self, price: Decimal, prior_price: Decimal | None = None
    ) -> PricePerUnit | None:
        """The same for another *price* with VAT: a wholesale one, or the
        one a message names."""
        return price_per_unit(
            price,
            prior_price,
            quantity=self.net_quantity,
            unit=self.net_quantity_unit,
        )

    @property
    @admin.display(description=_("Likes Count"))
    def likes_count(self) -> int:
        """Return the number of likes/favourites for this product."""
        # If annotation exists, use it
        if "likes_count" in self.__dict__:
            return self.__dict__["likes_count"]
        # Otherwise query the database
        return self.favourited_by.count()

    @likes_count.setter
    def likes_count(self, value):
        """Allow Django to set the annotation value."""
        self.__dict__["likes_count"] = value

    @property
    def review_average(self) -> float:
        """Return the average review rating for this product."""
        # If annotation exists, use it
        if "review_average" in self.__dict__:
            cached_value = self.__dict__["review_average"]
            return float(cached_value) if cached_value is not None else 0.0
        # Otherwise query the database
        avg = (
            self.reviews.get_queryset()
            .approved()
            .aggregate(avg=Avg("rate"))["avg"]
        )
        return float(avg) if avg is not None else 0.0

    @review_average.setter
    def review_average(self, value):
        """Allow Django to set the annotation value."""
        self.__dict__["review_average"] = value

    @property
    def review_count(self) -> int:
        """Return the number of approved reviews for this product."""
        # If annotation exists (stored as reviews_count), use it
        if "reviews_count" in self.__dict__:
            return self.__dict__["reviews_count"]
        # Otherwise query the database
        return self.reviews.get_queryset().approved().count()

    @review_count.setter
    def review_count(self, value):
        """Allow Django to set the annotation value."""
        self.__dict__["reviews_count"] = value

    @property
    def vat_percent(self) -> Decimal:
        return self.vat.value

    @property
    def vat_value(self) -> Money:
        """VAT of the price actually charged.

        The markdown reduces the NET price and VAT is charged on what is
        left, so ``final_price == price - discount_value + vat_value`` and
        ``final_price == price * (1 - p) * (1 + vat)``: a 10% markdown
        takes 10% off what the shopper pays. ``discount_value`` stays the
        markdown on the net price.
        """
        net = self.price.amount - self.discount_value.amount
        value = (net * self.vat_percent) / 100
        return Money(_quantize_cents(value), settings.DEFAULT_CURRENCY)

    @property
    def final_price(self) -> Money:
        price_currency = self.price.currency
        vat_value = (
            Money(self.vat_value.amount, price_currency)
            if self.vat_value.currency != price_currency
            else self.vat_value
        )
        discount_value = (
            Money(self.discount_value.amount, price_currency)
            if self.discount_value.currency != price_currency
            else self.discount_value
        )
        total = self.price + vat_value - discount_value
        return Money(_quantize_cents(total.amount), price_currency)

    @property
    def storefront_path(self) -> str:
        """The product page's path on the storefront, without a locale
        prefix — ``core.utils.tenant_urls`` adds the host and prefix."""
        return f"/products/{self.id}/{self.slug}"

    @property
    def ordered_images(self) -> list[ProductImage]:
        """Every image in display order: the main image, then ``sort_order``.

        Reads the ``with_ordered_images()`` prefetch when the queryset
        supplied it, so a serialized page stays O(1) queries.
        """
        prefetched = getattr(self, "_prefetched_images", None)
        if prefetched is not None:
            return prefetched
        return list(
            ProductImage.objects.filter(product_id=self.id).order_by(
                *ORDERED_IMAGES
            )
        )

    @property
    def image_paths(self) -> list[str]:
        """Storage path of every image, in the ``main_image_path`` format."""
        return [image.main_image_path for image in self.ordered_images]

    @property
    def main_image(self) -> ProductImage | None:
        """The main image: from the queryset optimizers' prefetch when
        there is one (no query per product), else one query."""
        prefetched = getattr(self, "_prefetched_main_images", None)
        if prefetched is None:
            prefetched = getattr(self, "_prefetched_images", None)
            if prefetched is not None:
                prefetched = [i for i in prefetched if i.is_main]
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return ProductImage.objects.filter(
            product_id=self.id, is_main=True
        ).first()

    @property
    def main_image_path(self) -> str:
        # ProductImage.main_image_path respects TenantFileSystemStorage:
        # the schema-prefixed path the media-stream UPLOADED_MEDIA route
        # resolves.
        product_image = self.main_image
        return product_image.main_image_path if product_image else ""

    @property
    def main_image_width(self) -> int | None:
        product_image = self.main_image
        return product_image.image_width if product_image else None

    @property
    def main_image_height(self) -> int | None:
        product_image = self.main_image
        return product_image.image_height if product_image else None
