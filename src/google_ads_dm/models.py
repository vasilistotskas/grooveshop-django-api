from __future__ import annotations

from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.utils.translation import gettext_lazy as _

from core.models import TimeStampMixinModel
from core.order_event_log import EventStatus


class GoogleAdsDmSkipReason(models.TextChoices):
    # A store with the feature off, or without its ids, or a platform
    # without its credential configuration, writes no row: it has not opted in,
    # and a row for every paid order of every store would dominate this
    # table. The INFO log line says why. These are the reasons for an order
    # of a store that did.
    NO_CONTEXT = "no_context", _("The order carries no Google Ads context")
    NO_IDENTIFIER = (
        "no_identifier",
        _("No click id, and no email or phone the shopper allowed to be sent"),
    )


class GoogleAdsDmEventLog(TimeStampMixinModel):
    """What became of the Google Ads purchase of one paid order.

    One row per order, which is what makes the send idempotent: the task
    finds the row, and a status other than ``PENDING`` ends it. A transient
    failure leaves the row ``PENDING`` for the retry. ``SENT`` means Google
    answered 2xx: the request passed its synchronous validation (the Data
    Manager API fails a whole request when an event fails it), not that the
    conversion was processed. Google processes the destinations after
    answering; ``request_id`` is what its request status and diagnostics are
    read with (``docs/google-ads-data-manager.md``).

    ``payload`` is the request body without the shopper's click id and the
    hashed email and phone, which are personal data.
    """

    order = models.OneToOneField(
        "order.Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="google_ads_dm_event",
        verbose_name=_("Order"),
    )
    status = models.CharField(
        _("Status"),
        max_length=16,
        choices=EventStatus.choices,
        default=EventStatus.PENDING,
    )
    skip_reason = models.CharField(
        _("Skip reason"),
        max_length=16,
        choices=GoogleAdsDmSkipReason.choices,
        blank=True,
        default="",
    )
    http_status = models.PositiveSmallIntegerField(
        _("HTTP status"),
        null=True,
        blank=True,
        help_text=_("What Google answered. Empty when no answer came back."),
    )
    request_id = models.CharField(
        _("Request ID"),
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "Google's ID of the accepted request, to look its status up with."
        ),
    )
    error_message = models.TextField(_("Error message"), blank=True, default="")
    payload = models.JSONField(
        _("Payload"),
        default=dict,
        blank=True,
        help_text=_(
            "The request body without the shopper's click id, email and "
            "phone, for replay during incident debugging."
        ),
    )

    class Meta(TimeStampMixinModel.Meta):
        verbose_name = _("Google Ads Event")
        verbose_name_plural = _("Google Ads Events")
        ordering = ("-created_at",)
        # The mixin's ``%(class)s_created_at_ix`` names run past
        # PostgreSQL's 32-character limit Django enforces (models.E034)
        # for this class: the same indexes, named short.
        indexes = [
            BTreeIndex(fields=["created_at"], name="googleadsdm_created_at_ix"),
            BTreeIndex(fields=["updated_at"], name="googleadsdm_updated_at_ix"),
            models.Index(fields=("status", "-created_at")),
        ]

    def __str__(self) -> str:  # pragma: no cover — repr only
        return f"purchase [{self.status}] order {self.order_id}"
