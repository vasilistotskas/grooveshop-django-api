"""What each promotion offered everybody, from one moment to another.

``Promotion`` and ``PromotionCode`` hold what is offered now. The price
records (``product.pricing.service``) are written by a run that comes later,
when the terms may have been edited, the code withdrawn or the promotion
deleted. So a row here keeps the terms as they were, with the products and
categories they covered, and the run works out what each product cost then.

``promotion.offer_periods`` writes them right after the change commits.
The only change of a row is closing the current one, and an ended one goes
once nothing reads it (``forget_unread_periods``). A change that
moves no price (a name, a description) begins no row, so the start of the
current one says since when these terms run.
"""

from __future__ import annotations

from django.db import models
from django.db.models import CheckConstraint, Q, UniqueConstraint
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta


class OfferPeriod(models.Model):
    id = models.BigAutoField(primary_key=True)
    #: Its number stays when the promotion is deleted.
    promotion = models.ForeignKey(
        "promotion.Promotion",
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        related_name="offer_periods",
        verbose_name=_("Promotion"),
    )
    #: What the engine reads of it (``promotion.offer_periods``).
    terms = models.JSONField(_("Terms"))
    starts_at = models.DateTimeField(_("Starts At"), null=True, blank=True)
    ends_at = models.DateTimeField(_("Ends At"), null=True, blank=True)
    valid_from = models.DateTimeField(_("Valid from"))
    valid_to = models.DateTimeField(_("Valid to"), null=True, blank=True)
    #: The change that began it noted it. Else a run found it, or it ran
    #: before this table was kept: it was offered from ``valid_from`` on at the
    #: least.
    start_was_seen = models.BooleanField(
        _("Its start was seen"), default=False, db_default=False
    )

    class Meta(TypedModelMeta):
        verbose_name = _("What a promotion offered")
        verbose_name_plural = _("What promotions offered")
        ordering = ["promotion_id", "valid_from"]
        constraints = [
            UniqueConstraint(
                fields=["promotion"],
                condition=Q(valid_to__isnull=True),
                name="offerperiod_one_current",
            ),
            CheckConstraint(
                condition=Q(valid_to__isnull=True)
                | Q(valid_to__gte=models.F("valid_from")),
                name="offerperiod_valid_range",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.promotion_id}: {self.valid_from} - {self.valid_to or ''}"
