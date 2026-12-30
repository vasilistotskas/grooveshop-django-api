from decimal import Decimal

from django.contrib.postgres.indexes import BTreeIndex
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from djmoney.models.fields import MoneyField
from parler.fields import TranslationsForeignKey
from parler.models import TranslatedFieldsModel

from core.models import TimeStampMixinModel, TranslatableModel, UUIDModel
from promotion.enum import (
    BenefitType,
    PromotionState,
    PromotionTrigger,
    TargetScope,
)
from promotion.managers.promotion import PromotionManager
lazy from product.pricing.offer_prices import OfferOfOnePiece
lazy from promotion.enum import ProductPromotionRelation
lazy from promotion.models.code import PromotionCode


class Promotion(TranslatableModel, TimeStampMixinModel, UUIDModel):
    id = models.BigAutoField(primary_key=True)
    trigger = models.CharField(
        _("Trigger"),
        max_length=10,
        choices=PromotionTrigger.choices,
        default=PromotionTrigger.CODE,
        help_text=_(
            "Automatic promotions apply to every eligible cart; "
            "code promotions require the shopper to enter a coupon code"
        ),
    )
    benefit_type = models.CharField(
        _("Benefit Type"),
        max_length=20,
        choices=BenefitType.choices,
        default=BenefitType.PERCENTAGE,
    )
    benefit_value = models.DecimalField(
        _("Benefit Value"),
        max_digits=11,
        decimal_places=2,
        default=Decimal("0.0"),
        help_text=_(
            "Percent (0-100) for percentage benefits, EUR amount for "
            "fixed-amount benefits, given once per order; ignored for free "
            "shipping"
        ),
    )
    target_scope = models.CharField(
        _("Target Scope"),
        max_length=10,
        choices=TargetScope.choices,
        default=TargetScope.ORDER,
    )
    products = models.ManyToManyField(
        "product.Product",
        related_name="promotions",
        blank=True,
        help_text=_("Only used when target scope is 'Specific products'"),
        verbose_name=_("Products"),
    )
    categories = models.ManyToManyField(
        "product.ProductCategory",
        related_name="promotions",
        blank=True,
        help_text=_(
            "Only used when target scope is 'Specific categories'; "
            "subcategories are included automatically"
        ),
        verbose_name=_("Categories"),
    )
    excluded_products = models.ManyToManyField(
        "product.Product",
        related_name="excluded_from_promotions",
        blank=True,
        help_text=_(
            "Never counted or discounted by this promotion, whatever "
            "the target scope"
        ),
        verbose_name=_("Excluded Products"),
    )
    excluded_categories = models.ManyToManyField(
        "product.ProductCategory",
        related_name="excluded_from_promotions",
        blank=True,
        help_text=_(
            "Products in these categories (subcategories included) are "
            "never counted or discounted by this promotion"
        ),
        verbose_name=_("Excluded Categories"),
    )
    exclude_discounted_products = models.BooleanField(
        _("Exclude Already-discounted Products"),
        default=False,
        help_text=_(
            "Skip products that already carry a product-level markdown "
            "(discount percent > 0)"
        ),
    )
    min_quantity = models.PositiveIntegerField(
        _("Minimum Quantity"),
        null=True,
        blank=True,
        help_text=_(
            "Minimum number of ELIGIBLE units (after scope and "
            "exclusions) the cart must contain"
        ),
    )
    # ── BXGY / FREE_GIFT benefit parameters ──────────────────────
    buy_quantity = models.PositiveIntegerField(
        _("Buy Quantity"),
        null=True,
        blank=True,
        help_text=_(
            "BXGY: eligible units the shopper must buy per application"
        ),
    )
    get_quantity = models.PositiveIntegerField(
        _("Get Quantity"),
        null=True,
        blank=True,
        help_text=_(
            "BXGY: units discounted per application. FREE_GIFT: gift "
            "units added to the order"
        ),
    )
    get_discount_percent = models.DecimalField(
        _("Get Discount Percent"),
        max_digits=5,
        decimal_places=2,
        default=Decimal(100),
        help_text=_(
            "BXGY: discount applied to the 'get' units — 100 means "
            "free, 50 means half price"
        ),
    )
    get_products = models.ManyToManyField(
        "product.Product",
        related_name="promotions_as_reward",
        blank=True,
        help_text=_(
            "BXGY: the reward pool (empty = same products as the buy "
            "side). FREE_GIFT: the gift product (set exactly one)."
        ),
        verbose_name=_("Reward Products"),
    )
    min_subtotal = MoneyField(
        _("Minimum Subtotal"),
        max_digits=11,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=_(
            "Cart items total (incl. VAT) required for the promotion to apply"
        ),
    )
    first_order_only = models.BooleanField(
        _("First Order Only"),
        default=False,
        help_text=_(
            "Apply only to customers with no previous orders. For guests "
            "this is checked against the checkout email and is best-effort."
        ),
    )
    is_active = models.BooleanField(_("Active"), default=False)
    starts_at = models.DateTimeField(_("Starts At"), null=True, blank=True)
    ends_at = models.DateTimeField(_("Ends At"), null=True, blank=True)
    stackable = models.BooleanField(
        _("Stackable"),
        default=False,
        help_text=_(
            "Stackable promotions combine with each other on the same "
            "product. A non-stackable one is alone on the product: each "
            "product in the cart gets the one that saves the customer "
            "most, and other products can get another promotion. Of the "
            "non-stackable amounts off the whole order, an order gets one. "
            "Ignored for free shipping and gifts, which always combine."
        ),
    )
    priority = models.PositiveIntegerField(
        _("Priority"),
        default=0,
        help_text=_(
            "Lower numbers apply first among stackable promotions, and are "
            "preferred between two that save the customer the same"
        ),
    )
    max_discount_amount = MoneyField(
        _("Maximum Discount Amount"),
        max_digits=11,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=_(
            "The most this promotion takes off one order. With a maximum, "
            "the product page does not show the discount in the price."
        ),
    )
    usage_limit_total = models.PositiveIntegerField(
        _("Total Usage Limit"),
        null=True,
        blank=True,
        help_text=_("Maximum number of orders that may use this promotion"),
    )
    usage_limit_per_customer = models.PositiveIntegerField(
        _("Per-customer Usage Limit"),
        null=True,
        blank=True,
    )

    objects: PromotionManager = PromotionManager()
    name: str
    codes: RelatedManager[PromotionCode]
    translations: RelatedManager[PromotionTranslation]
    #: Set on an instance for one evaluation (``engine.scope``).
    _included_category_ids: set[int]
    _excluded_category_ids: set[int]
    _included_product_ids: set[int]
    _excluded_product_ids: set[int]
    #: Annotated by ``offers.load_offered_promotions``: whether the page's
    #: price holds it.
    is_shown: bool
    #: By ``offers.load_listed_promotions``, beside that: whether it can be a
    #: price of one piece, and its codes a shopper may be told of.
    offers_price: bool
    publishable_codes: list[PromotionCode]
    #: How the product a serializer answers for relates to this promotion
    #: (``views.ProductOffersView``).
    _product_relation: ProductPromotionRelation
    #: What it is for one piece of that product, set beside the relation.
    _offer_of_one_piece: OfferOfOnePiece

    class Meta(TypedModelMeta):
        verbose_name = _("Promotion")
        verbose_name_plural = _("Promotions")
        ordering = ["-created_at"]
        db_table = "promotion"
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(
                fields=["is_active", "starts_at", "ends_at"],
                name="promotion_live_ix",
            ),
            BTreeIndex(fields=["trigger"], name="promotion_trigger_ix"),
        ]

    def __str__(self):
        name = self.safe_translation_getter("name", any_language=True)
        if name:
            return name
        if self.pk is None:
            return gettext("Promotion")
        return gettext("Promotion %(id)s") % {"id": self.pk}

    def clean(self):
        super().clean()
        if self.benefit_type == BenefitType.PERCENTAGE and not (
            Decimal(0) < self.benefit_value <= Decimal(100)
        ):
            raise ValidationError(
                {
                    "benefit_value": _(
                        "Percentage benefits require a value between 0 and 100."
                    )
                }
            )
        if (
            self.benefit_type == BenefitType.FIXED_AMOUNT
            and self.benefit_value <= 0
        ):
            raise ValidationError(
                {
                    "benefit_value": _(
                        "Fixed-amount benefits require a positive value."
                    )
                }
            )
        if self.starts_at and self.ends_at and self.starts_at >= self.ends_at:
            raise ValidationError({"ends_at": _("End must be after start.")})
        if self.benefit_type == BenefitType.BXGY:
            if not self.buy_quantity or not self.get_quantity:
                raise ValidationError(
                    {
                        "buy_quantity": _(
                            "BXGY promotions need both a buy quantity "
                            "and a get quantity."
                        )
                    }
                )
            if not (Decimal(0) < self.get_discount_percent <= Decimal(100)):
                raise ValidationError(
                    {
                        "get_discount_percent": _(
                            "Get-discount percent must be between 0 and 100."
                        )
                    }
                )
        if self.benefit_type == BenefitType.FREE_GIFT and (
            not self.get_quantity or self.get_quantity < 1
        ):
            raise ValidationError(
                {
                    "get_quantity": _(
                        "Free-gift promotions need a gift quantity of "
                        "at least 1."
                    )
                }
            )

    @property
    def state(self) -> PromotionState:
        """Switched off is a draft; switched on, its window decides."""
        if not self.is_active:
            return PromotionState.DRAFT
        now = timezone.now()
        if self.starts_at and self.starts_at > now:
            return PromotionState.SCHEDULED
        if self.ends_at and self.ends_at <= now:
            return PromotionState.ENDED
        return PromotionState.LIVE

    @property
    def is_live(self) -> bool:
        """Active and inside the schedule window right now."""
        return self.state == PromotionState.LIVE


class PromotionTranslation(TranslatedFieldsModel):
    master = TranslationsForeignKey(
        Promotion,
        related_name="translations",
        on_delete=models.CASCADE,
    )
    name = models.CharField(_("Name"), max_length=255)
    description = models.TextField(_("Description"), blank=True, default="")

    class Meta:
        unique_together = [("language_code", "master")]
        db_table = "promotion_translation"

    def __str__(self):
        return self.name
