"""A customer's statement that they withdraw from an order (art. 11a of
Directive 2011/83/EU; art. 3ζα ν. 2251/1994 in Greece).

The statement and its lines are written once, by
``order.withdrawals.service``; staff move its status and write a note, and
nothing else about it changes, but ``OrderWithdrawalItem.restocked``, the one
value that moves after the statement is sent. Money moves only through the
refund flow (``order.refunds.service``), whose attempts name the statement
they pay (``RefundAttempt.withdrawal``).
"""

from __future__ import annotations

from django.contrib.postgres.indexes import BTreeIndex
from django.core.validators import MaxLengthValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel, UUIDModel
from order.enum.withdrawal import (
    OrderWithdrawalRefundedBy,
    OrderWithdrawalStatus,
)

#: The period art. 9 of Directive 2011/83/EU gives, which a store can
#: lengthen with ``RETURN_WINDOW_DAYS`` and never shorten. Lives with the
#: models because ``Order.withdrawal_period_days`` is declared and
#: constrained against it; the service reads it from here too.
LEGAL_WITHDRAWAL_DAYS = 14

#: The longest reason a customer may give; a reason is never required.
WITHDRAWAL_REASON_MAX_LENGTH = 1000

#: The most lines one statement may name: a bound on the request, far above
#: the lines of any order a shopper places.
WITHDRAWAL_LINES_MAX = 100


class OrderWithdrawal(TimeStampMixinModel, UUIDModel):
    id = models.BigAutoField(primary_key=True)
    order = models.ForeignKey(
        "order.Order",
        related_name="withdrawals",
        on_delete=models.CASCADE,
        verbose_name=_("Order"),
    )
    full_name = models.CharField(_("Full name"), max_length=255)
    email = models.EmailField(
        _("Email"),
        max_length=255,
        help_text=_("Where the acknowledgement of the statement went."),
    )
    reason = models.TextField(
        _("Reason"),
        blank=True,
        default="",
        validators=[MaxLengthValidator(WITHDRAWAL_REASON_MAX_LENGTH)],
        help_text=_("Optional: a customer never has to give one."),
    )
    submitted_at = models.DateTimeField(
        _("Submitted at"), default=timezone.now, editable=False
    )
    status = models.CharField(
        _("Status"),
        max_length=20,
        choices=OrderWithdrawalStatus.choices,
        default=OrderWithdrawalStatus.SUBMITTED,
    )
    refunded_by = models.CharField(
        _("Refunded by"),
        max_length=10,
        choices=OrderWithdrawalRefundedBy.choices,
        blank=True,
        default="",
        db_default="",
        editable=False,
        help_text=_(
            "What made the statement refunded: its settled refunds, or "
            "staff confirming money paid back elsewhere. Empty until then."
        ),
    )
    staff_note = models.TextField(
        _("Staff note"),
        blank=True,
        default="",
        help_text=_("For the store's staff only; never shown to the customer."),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Order withdrawal")
        verbose_name_plural = _("Order withdrawals")
        ordering = ["-submitted_at", "-id"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["status"], name="order_withdrawal_status_ix"),
            BTreeIndex(
                fields=["submitted_at"], name="order_withdrawal_submit_ix"
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(status=OrderWithdrawalStatus.REFUNDED)
                    & ~models.Q(refunded_by="")
                )
                | (
                    ~models.Q(status=OrderWithdrawalStatus.REFUNDED)
                    & models.Q(refunded_by="")
                ),
                name="order_withdrawal_refunded_by_status",
            ),
        ]

    def __str__(self) -> str:
        return gettext("Withdrawal %(id)s of order %(order)s") % {
            "id": self.pk,
            "order": self.order_id,
        }


class OrderWithdrawalItem(models.Model):
    """One order line, and how many of its units the statement covers."""

    id = models.BigAutoField(primary_key=True)
    withdrawal = models.ForeignKey(
        OrderWithdrawal,
        related_name="items",
        on_delete=models.CASCADE,
        verbose_name=_("Withdrawal"),
    )
    # RESTRICT: a line is not deleted from under a statement, but deleting
    # the whole order takes both.
    order_item = models.ForeignKey(
        "order.OrderItem",
        related_name="withdrawal_items",
        on_delete=models.RESTRICT,
        verbose_name=_("Order line"),
    )
    quantity = models.PositiveIntegerField(_("Quantity"))
    restocked = models.PositiveIntegerField(
        _("Restocked"),
        default=0,
        db_default=0,
        editable=False,
        help_text=_(
            "Units of the line put back on the shelf for this statement. "
            "Only the withdrawal service writes it."
        ),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Order withdrawal line")
        verbose_name_plural = _("Order withdrawal lines")
        ordering = ["pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1),
                name="order_withdrawal_item_quantity_gte_1",
            ),
            models.CheckConstraint(
                condition=models.Q(restocked__lte=models.F("quantity")),
                name="order_wd_item_restocked_lte_qty",
            ),
            models.UniqueConstraint(
                fields=["withdrawal", "order_item"],
                name="order_withdrawal_item_line_once",
            ),
        ]

    def __str__(self) -> str:
        return gettext("%(product)s × %(quantity)s") % {
            "product": self.order_item.product_name,
            "quantity": self.quantity,
        }
