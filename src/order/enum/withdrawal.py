from django.db import models
from django.utils.translation import gettext_lazy as _


class OrderWithdrawalStatus(models.TextChoices):
    """Where the store is with a customer's withdrawal statement.

    A statement takes effect when the customer sends it; these say what
    staff have done with it. Only ``REJECTED`` gives its units back to the
    order (``order.withdrawals.service``).
    """

    SUBMITTED = "submitted", _("Submitted")
    ACCEPTED = "accepted", _("Accepted")
    REJECTED = "rejected", _("Rejected")
    REFUNDED = "refunded", _("Refunded")


class OrderWithdrawalRefundedBy(models.TextChoices):
    """What made a statement ``REFUNDED``: the settled refunds made for it,
    or staff confirming money paid back elsewhere. A failed refund reopens
    only the first kind (``order.withdrawals.service``)."""

    REFUNDS = "refunds", _("Settled refunds")
    STAFF = "staff", _("Staff")
