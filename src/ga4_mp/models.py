from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from core.models import TimeStampMixinModel


class Ga4MpEventStatus(models.TextChoices):
    PENDING = "pending", _("Pending")
    SENT = "sent", _("Sent")
    FAILED = "failed", _("Failed")
    SKIPPED = "skipped", _("Skipped")


class Ga4MpSkipReason(models.TextChoices):
    # A store with the feature off, or without its measurement ID or API
    # secret, writes no row: it has not opted in, and a row for every paid
    # order of every store would dominate this table. The INFO log line says
    # why. These are the reasons for an order of a store that did.
    NO_CONTEXT = "no_context", _("The order carries no GA4 client context")
    TOO_OLD = "too_old", _("Paid too long before the send")


class Ga4MpEventLog(TimeStampMixinModel):
    """What became of the ``purchase`` of one paid order.

    One row per order, which is what makes the send idempotent: the task
    finds the row, and a status other than ``PENDING`` ends it. A transient
    failure leaves the row ``PENDING`` for the retry. Google answers 2xx
    whenever it received the request, so ``SENT`` means received, not
    accepted: a payload Google cannot use is reported only by the validation
    endpoint (``docs/ga4-measurement-protocol.md``).

    ``payload`` is the request body without the shopper's ``client_id`` and
    ``session_id``, the browser identifiers the order's ``ga4`` context holds
    as personal data.
    """

    order = models.OneToOneField(
        "order.Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ga4_mp_event",
        verbose_name=_("Order"),
    )
    status = models.CharField(
        _("Status"),
        max_length=16,
        choices=Ga4MpEventStatus.choices,
        default=Ga4MpEventStatus.PENDING,
    )
    skip_reason = models.CharField(
        _("Skip reason"),
        max_length=16,
        choices=Ga4MpSkipReason.choices,
        blank=True,
        default="",
    )
    http_status = models.PositiveSmallIntegerField(
        _("HTTP status"),
        null=True,
        blank=True,
        help_text=_("What Google answered. Empty when no answer came back."),
    )
    error_message = models.TextField(_("Error message"), blank=True, default="")
    payload = models.JSONField(
        _("Payload"),
        default=dict,
        blank=True,
        help_text=_(
            "The request body without the shopper's client and session "
            "ids, for replay during incident debugging."
        ),
    )

    class Meta(TimeStampMixinModel.Meta):
        verbose_name = _("GA4 Event")
        verbose_name_plural = _("GA4 Events")
        ordering = ("-created_at",)
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            models.Index(fields=("status", "-created_at")),
        ]

    def __str__(self) -> str:  # pragma: no cover — repr only
        return f"purchase [{self.status}] order {self.order_id}"
