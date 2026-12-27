from django.db import models
from django.utils.translation import gettext_lazy as _


class PromotionTrigger(models.TextChoices):
    AUTOMATIC = "AUTOMATIC", _("Automatic")
    CODE = "CODE", _("Coupon code")


class BenefitType(models.TextChoices):
    # BUNDLE is deliberately NOT a benefit type: bundles are a catalog
    # construct (a composite product with component stock), not a cart
    # rule — see the promotions design notes.
    PERCENTAGE = "PERCENTAGE", _("Percentage off")
    FIXED_AMOUNT = "FIXED_AMOUNT", _("Fixed amount off")
    FREE_SHIPPING = "FREE_SHIPPING", _("Free shipping")
    BXGY = "BXGY", _("Buy X get Y discounted")
    FREE_GIFT = "FREE_GIFT", _("Free gift item")


class PromotionState(models.TextChoices):
    """Where a promotion stands (``Promotion.state``)."""

    DRAFT = "draft", _("Draft")
    SCHEDULED = "scheduled", _("Scheduled")
    LIVE = "live", _("Live")
    ENDED = "ended", _("Ended")


class TargetScope(models.TextChoices):
    ORDER = "ORDER", _("Entire order")
    PRODUCTS = "PRODUCTS", _("Specific products")
    CATEGORIES = "CATEGORIES", _("Specific categories")


class CouponRejectionReason(models.TextChoices):
    """Machine-readable reasons a coupon code is refused.

    Values follow the ACP discount-extension error vocabulary
    (schema.discount.json, 2026-01-27) so the agent gateway can pass
    them through verbatim in its follow-up release.
    """

    INVALID = "discount_code_invalid", _("The code does not exist")
    EXPIRED = "discount_code_expired", _("The promotion has ended")
    NOT_STARTED = (
        "discount_code_not_started",
        _("The promotion has not started yet"),
    )
    MINIMUM_NOT_MET = (
        "discount_code_minimum_not_met",
        _("The cart does not meet the promotion's minimum yet"),
    )
    USAGE_LIMIT_REACHED = (
        "discount_code_usage_limit_reached",
        _("The code has reached its usage limit"),
    )
    COMBINATION_DISALLOWED = (
        "discount_code_combination_disallowed",
        # Every code on a wholesale cart that takes no promotions, too.
        _(
            "The cart already has an equal or better offer, or wholesale "
            "prices that codes do not apply to"
        ),
    )
    USER_INELIGIBLE = (
        "discount_code_user_ineligible",
        _("The customer is not eligible for this promotion"),
    )
    # Outside the ACP enum: the agent gateway reports it as
    # discount_code_invalid (``mapDiscountReason``), the storefront and
    # admin keep the precise wording.
    NOT_APPLICABLE = (
        "discount_code_not_applicable",
        _("No item in the cart qualifies for this promotion"),
    )
    # Outside the ACP enum too: a gift code whose gift is inactive or out
    # of stock. Never blocks order creation — a freebie that ran out must
    # not hold the paid goods hostage (``CheckoutOrderFields._inject_promotion_gifts``).
    GIFT_UNAVAILABLE = (
        "discount_code_gift_unavailable",
        _("The gift for this code is not available right now"),
    )


class ProductOfferStanding(models.TextChoices):
    """What an offer is for one piece of the product whose page lists it, and
    so what its row may say (``docs/offered-prices.md``)."""

    PRICE = "PRICE", _("A price of one piece")
    OUTDONE = "OUTDONE", _("Another offer gives one piece as much or more")
    UNAVAILABLE = "UNAVAILABLE", _("The product cannot be bought now")
    TERMS = "TERMS", _("It asks for more than one piece, or is no price")


class ProductPromotionRelation(models.TextChoices):
    """Why a promotion is shown on a given product's page.

    The storefront phrases the offer differently for each — "this
    product is 20% off" reads nothing like "buy two of these and this
    one is your gift" — and ranks the specific relations above the
    store-wide one, so the reason has to travel with the row rather
    than be re-derived from ``target_scope`` (which cannot express
    REWARD at all).
    """

    PRODUCT = "PRODUCT", _("Targets this product")
    REWARD = "REWARD", _("This product is the reward")
    CATEGORY = "CATEGORY", _("Targets this product's category")
    ORDER = "ORDER", _("Applies to the whole order")


class OfferKind(models.TextChoices):
    """Why a product counts as "on offer" in the catalogue.

    A product-level markdown wins over a promotion: the storefront
    shows the concrete "-20%" it can compute from ``discount_percent``
    and falls back to a generic offer badge only when a promotion is the
    sole reason. "Not on offer" is ``None``, never a member.
    """

    MARKDOWN = "MARKDOWN", _("Product markdown")
    PROMOTION = "PROMOTION", _("Live promotion")
