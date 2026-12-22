from django.db import models
from django.utils.translation import gettext_lazy as _


class TransactionType(models.TextChoices):
    EARN = "EARN", _("Earn")
    REDEEM = "REDEEM", _("Redeem")
    EXPIRE = "EXPIRE", _("Expire")
    ADJUST = "ADJUST", _("Adjust")
    BONUS = "BONUS", _("Bonus")


class ReferralRefusal(models.TextChoices):
    """Why a referral paid nothing, or not the referrer's part."""

    EXISTING_CUSTOMER = (
        "EXISTING_CUSTOMER",
        _("The friend had already ordered from the store"),
    )
    UNVERIFIED_EMAIL = (
        "UNVERIFIED_EMAIL",
        _("The friend has no verified email address"),
    )
    SAME_EMAIL = (
        "SAME_EMAIL",
        _("The friend and the referrer use the same email address"),
    )
    SAME_ADDRESS = (
        "SAME_ADDRESS",
        _("The order went to an address the referrer uses"),
    )
    FRIENDS_ADDRESS = (
        "FRIENDS_ADDRESS",
        _("The order went to the address of another friend already rewarded"),
    )
    ORDER_REFUNDED = (
        "ORDER_REFUNDED",
        _("The order was refunded or charged back"),
    )
    WHOLESALE_ORDER = (
        "WHOLESALE_ORDER",
        _("The order was wholesale and earns no points"),
    )
    REFERRER_GONE = (
        "REFERRER_GONE",
        _("The referrer deleted their account"),
    )
    REFERRER_LIMIT = (
        "REFERRER_LIMIT",
        _(
            "The referrer had already been rewarded for as many friends as "
            "the store allows"
        ),
    )


class PriceBasis(models.TextChoices):
    PRICE_EXCL_VAT_NO_DISCOUNT = (
        "price_excl_vat_no_discount",
        _("Price excluding VAT, without discount"),
    )
    PRICE_EXCL_VAT_WITH_DISCOUNT = (
        "price_excl_vat_with_discount",
        _("Discounted price excluding VAT"),
    )
    PRICE_INCL_VAT_NO_DISCOUNT = (
        "price_incl_vat_no_discount",
        _("Price with VAT, without discount"),
    )
    FINAL_PRICE = "final_price", _("Final sale price (with VAT and discount)")
