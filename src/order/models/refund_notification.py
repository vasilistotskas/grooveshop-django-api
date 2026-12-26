from __future__ import annotations

from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta


class RefundNotification(models.Model):
    """The mark on the confirmation email of one refund: which task is
    sending it, or that none is any more.

    A refund's email is sent once, by the task that wrote this row
    (``order.communications.email_claim``). The row is deleted when that task
    gives up, so a later one can send. Once the email is sent, or was due
    while the store had it turned off, the row names no task.

    A side table rather than a column on ``PaymentTransaction``: the
    ledger's rows are the money facts and are never updated, and who has
    been told about a refund is bookkeeping with a lifecycle of its own.
    """

    id = models.BigAutoField(primary_key=True)
    refund = models.OneToOneField(
        "order.PaymentTransaction",
        related_name="notification",
        # Follows the ledger row: the claim means nothing without it, and
        # it lets a whole order's ledger be removed in one statement.
        on_delete=models.CASCADE,
        verbose_name=_("Refund"),
        help_text=_("The refund whose confirmation email this claims."),
    )
    sending_task = models.CharField(
        _("Sending task"),
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The id of the task that is sending the email. Empty when no "
            "task is."
        ),
    )
    created_at = models.DateTimeField(_("Created At"), auto_now_add=True)

    class Meta(TypedModelMeta):
        verbose_name = _("Refund Notification")
        verbose_name_plural = _("Refund Notifications")

    def __str__(self) -> str:
        return gettext("Notification of refund %(refund)s") % {
            "refund": self.refund_id,
        }
