from django.db import models
from django.utils.translation import gettext_lazy as _


class ReviewStatus(models.TextChoices):
    NEW = "NEW", _("Waiting for approval")
    TRUE = "TRUE", _("Approved")
    FALSE = "FALSE", _("Rejected")


class RateEnum(models.IntegerChoices):
    ONE = 1, _("One")
    TWO = 2, _("Two")
    THREE = 3, _("Three")
    FOUR = 4, _("Four")
    FIVE = 5, _("Five")
    SIX = 6, _("Six")
    SEVEN = 7, _("Seven")
    EIGHT = 8, _("Eight")
    NINE = 9, _("Nine")
    TEN = 10, _("Ten")

    @property
    def stars(self) -> str:
        """The rate on the five-star scale shoppers see ("4.5/5"): it runs 1
        to 10 (half stars), so the stars are half of it."""
        return f"{self.value / 2:g}/5"
