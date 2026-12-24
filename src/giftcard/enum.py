from django.db import models
from django.utils.translation import gettext_lazy as _


class GiftCardStatus(models.TextChoices):
    ACTIVE = "ACTIVE", _("Active")
    DISABLED = "DISABLED", _("Disabled")


class GiftCardSource(models.TextChoices):
    ADMIN = "ADMIN", _("Issued by admin")
    PURCHASE = "PURCHASE", _("Purchased in store")


class GiftCardTransactionKind(models.TextChoices):
    """Signed ledger kinds: ISSUE / REFUND_CREDIT / positive ADJUST add
    balance; REDEEM / EXPIRE / negative ADJUST remove it."""

    ISSUE = "ISSUE", _("Issue")
    REDEEM = "REDEEM", _("Redeem")
    REFUND_CREDIT = "REFUND_CREDIT", _("Refund credit")
    ADJUST = "ADJUST", _("Adjust")
    EXPIRE = "EXPIRE", _("Expire")


class GiftCardPurchaseStatus(models.TextChoices):
    PENDING = "PENDING", _("Pending payment")
    PAID = "PAID", _("Paid")
    FAILED = "FAILED", _("Failed")
    CANCELED = "CANCELED", _("Canceled")


class GiftCardWithdrawalStatus(models.TextChoices):
    """A statement waits for its refund, or is closed: refunded, or
    rejected by staff. No "accepted": nothing comes back to the store."""

    SUBMITTED = "SUBMITTED", _("Submitted")
    REFUNDED = "REFUNDED", _("Refunded")
    REJECTED = "REJECTED", _("Rejected")


class GiftCardDisputeStatus(models.TextChoices):
    """Where the dispute of a purchase's payment stands. A purchase that was
    never disputed has none (an empty string)."""

    OPEN = "OPEN", _("Open")
    LOST = "LOST", _("Lost")
    # An inquiry that closed without becoming a dispute counts as won.
    WON = "WON", _("Won")
