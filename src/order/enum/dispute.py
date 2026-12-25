from django.db import models
from django.utils.translation import gettext_lazy as _


class DisputeReading(models.TextChoices):
    """How a dispute of a payment stands when its provider is asked now
    (``PaymentProvider.read_disputes``)."""

    OPEN = "OPEN", _("Open")
    LOST = "LOST", _("Lost")
    WON = "WON", _("Closed without a loss")
    #: The provider shows no dispute of the payment.
    NONE = "NONE", _("No dispute")
    UNREADABLE = "UNREADABLE", _("Could not be read")
