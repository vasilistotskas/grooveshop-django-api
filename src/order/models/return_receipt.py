"""The return receipt (myDATA 10.2) of a parcel that came back undelivered.

Α.1123/2024 Annex ΙΙ §1.2.4.2 (as replaced by Α.1233/2026): when a movement's
goods are not delivered, "the issuer issues a quantity receipt (10.2) for the
goods returned, linked to the movement document first issued", and the
movement is completed. The platform's movement document is the order's retail
receipt with movement indication (:class:`~order.models.invoice.Invoice`,
``movement``), so a receipt whose parcel comes back undelivered gets one
``ReturnReceipt``. It documents quantities only: the money side of the return
is the retail credit document (11.4,
:class:`~order.models.retail_credit.RetailCredit`), which neither waits for
this document nor is waited for.
"""

from __future__ import annotations

from datetime import timedelta
from typing import ClassVar, Self

from django.conf import settings
from django.contrib.postgres.indexes import BTreeIndex
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel, UUIDModel
from order.models.invoice import MyDataRegistration, MyDataStatus
lazy from order.accounting.mydata.types import (
    ERROR_DUPLICATE_UID,
    ERROR_NO_ANSWER,
    ERRORS_COURIER_HAS_NOT_DECLARED,
)

RETURN_NUMBER_FORMAT = "RET-{year}-{number:06d}"


class ReturnCounter(models.Model):
    """One row per fiscal year; the return receipts' own gapless sequence,
    a series of its own at AADE like the receipts' and the credits'."""

    year = models.PositiveIntegerField(_("Year"), unique=True)
    next_number = models.PositiveIntegerField(_("Next Number"), default=1)

    class Meta(TypedModelMeta):
        verbose_name = _("Return Receipt Counter")
        verbose_name_plural = _("Return Receipt Counters")

    def __str__(self) -> str:
        return gettext("%(year)s: next number %(number)s") % {
            "year": self.year,
            "number": self.next_number,
        }

    @classmethod
    def allocate(cls, year: int) -> str:
        """Atomically reserve the next return receipt number for ``year``."""
        with transaction.atomic():
            counter, _created = cls.objects.select_for_update().get_or_create(
                year=year, defaults={"next_number": 1}
            )
            number = counter.next_number
            counter.next_number = number + 1
            counter.save(update_fields=["next_number"])
        return RETURN_NUMBER_FORMAT.format(year=year, number=number)


class ReturnReceiptQuerySet(models.QuerySet["ReturnReceipt"]):
    def live(self) -> Self:
        """Every one but those canceled: a receipt has at most one."""
        return self.exclude(mydata_status=MyDataStatus.CANCELED)

    def held_by_aade(self) -> Self:
        """The live ones AADE registered, or may have: a send of theirs has
        no answer that decides it, or AADE answered that it holds the uid
        (228) and its MARK was not found."""
        return self.live().filter(
            models.Q(mydata_mark__isnull=False)
            | models.Q(mydata_unanswered_since__isnull=False)
            | models.Q(
                mydata_status=MyDataStatus.SUBMITTED,
                mydata_error_code__in=["", ERROR_NO_ANSWER],
            )
            | models.Q(mydata_error_code=ERROR_DUPLICATE_UID)
        )

    def movement_open(self) -> Self:
        """Registered with AADE, their movement not closed there yet."""
        return self.filter(
            mydata_status=MyDataStatus.CONFIRMED,
            movement_closed_at__isnull=True,
        )

    def close_to_ask(self, *, at) -> Self:
        """The movements to ask AADE to close again at *at*: never asked or
        not answered, untouched for ``MYDATA_RETRY_AFTER_MINUTES``; or
        waiting for the courier to declare the failed delivery, last asked
        ``MYDATA_RETURN_CLOSE_RETRY_HOURS`` ago. One AADE refused for any
        other reason waits for staff."""
        return self.movement_open().filter(
            models.Q(
                movement_close_code__in=["", ERROR_NO_ANSWER],
                updated_at__lte=at
                - timedelta(minutes=settings.MYDATA_RETRY_AFTER_MINUTES),
            )
            | models.Q(
                movement_close_code__in=ERRORS_COURIER_HAS_NOT_DECLARED,
                movement_close_asked_at__lte=at
                - timedelta(hours=settings.MYDATA_RETURN_CLOSE_RETRY_HOURS),
            )
        )

    def to_check(self) -> Self:
        """The ones staff should look at: AADE refused the return receipt
        (its content, or the store's credentials, which leaves the row
        SUBMITTED) or to close the movement (for any reason but a courier
        that has not declared the failed delivery yet); or either is still
        undone ``MYDATA_RETURN_CLOSE_OVERDUE_HOURS`` later, whatever the
        reason."""
        overdue = timezone.now() - timedelta(
            hours=settings.MYDATA_RETURN_CLOSE_OVERDUE_HOURS
        )
        unregistered = models.Q(mydata_mark__isnull=True) & (
            models.Q(mydata_status=MyDataStatus.REJECTED)
            | ~models.Q(mydata_error_code__in=["", ERROR_NO_ANSWER])
            | models.Q(created_at__lte=overdue)
        )
        refused_to_close = ~models.Q(
            movement_close_code__in=[
                "",
                ERROR_NO_ANSWER,
                *ERRORS_COURIER_HAS_NOT_DECLARED,
            ]
        )
        movement_open = models.Q(
            mydata_mark__isnull=False, movement_closed_at__isnull=True
        ) & (refused_to_close | models.Q(mydata_confirmed_at__lte=overdue))
        return self.live().filter(unregistered | movement_open)


class ReturnReceiptManager(
    models.Manager["ReturnReceipt", ReturnReceiptQuerySet]
):
    _queryset_class = ReturnReceiptQuerySet

    def live(self) -> ReturnReceiptQuerySet:
        return self.get_queryset().live()

    def held_by_aade(self) -> ReturnReceiptQuerySet:
        return self.get_queryset().held_by_aade()

    def movement_open(self) -> ReturnReceiptQuerySet:
        return self.get_queryset().movement_open()

    def close_to_ask(self, *, at) -> ReturnReceiptQuerySet:
        return self.get_queryset().close_to_ask(at=at)

    def to_check(self) -> ReturnReceiptQuerySet:
        return self.get_queryset().to_check()


class ReturnReceipt(TimeStampMixinModel, UUIDModel, MyDataRegistration):
    """The quantity receipt (10.2) for the goods of the order's receipt whose
    parcel came back undelivered, one per receipt. One issued in error is
    canceled in myDATA, and only then may staff issue another.

    What it declares is the receipt's own stored movement
    (``Invoice.movement``: the goods, the parties and the two addresses,
    which AADE holds), so nothing of it is copied here. It is no document
    for the customer: it has no PDF, and AADE's page of it is
    ``mydata_qr_url``, when AADE gives one.
    """

    keeps_pdf: ClassVar[bool] = False

    order = models.ForeignKey(
        "order.Order",
        related_name="return_receipts",
        on_delete=models.PROTECT,
        verbose_name=_("Order"),
    )
    invoice = models.ForeignKey(
        "order.Invoice",
        related_name="return_receipts",
        on_delete=models.PROTECT,
        verbose_name=_("Receipt of the parcel"),
        help_text=_(
            "The retail receipt (11.1) with movement indication whose parcel "
            "came back undelivered. A receipt declares one movement, so it "
            "has one return receipt at a time."
        ),
    )
    return_number = models.CharField(
        _("Return Receipt Number"),
        max_length=32,
        unique=True,
        help_text=_(
            "Sequential identifier in the form ``RET-{YEAR}-{NNNNNN}``."
        ),
    )
    issue_date = models.DateField(_("Issue Date"), default=timezone.localdate)
    movement_closed_at = models.DateTimeField(
        _("Movement Closed At"),
        null=True,
        blank=True,
        help_text=_(
            "When myDATA closed the movement of the parcel's receipt "
            "(ConfirmDeliveryReturn), or answered that it is closed already."
        ),
    )
    movement_close_mark = models.BigIntegerField(
        _("Movement Close MARK"),
        null=True,
        blank=True,
        help_text=_(
            "The MARK of the return in myDATA. Empty for a movement that was "
            "closed already when the platform asked."
        ),
    )
    movement_close_asked_at = models.DateTimeField(
        _("Movement Close Asked At"),
        null=True,
        blank=True,
        help_text=_("When myDATA was last asked to close the movement."),
    )
    movement_close_code = models.CharField(
        _("Movement Close Answer"),
        max_length=10,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The code myDATA last answered instead of closing the movement. "
            "827 and 828: the courier has not declared the failed delivery "
            "yet, and it is asked again automatically."
        ),
    )
    movement_close_message = models.TextField(
        _("Movement Close Message"),
        blank=True,
        default="",
        db_default="",
        help_text=_("The message that came with that code."),
    )

    objects: ReturnReceiptManager = ReturnReceiptManager()

    class Meta(TypedModelMeta):
        verbose_name = _("Return Receipt")
        verbose_name_plural = _("Return Receipts")
        ordering = ["-issue_date", "-return_number"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(
                fields=["mydata_status"], name="returnrcpt_mydata_status_ix"
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["invoice"],
                condition=~models.Q(mydata_status=MyDataStatus.CANCELED),
                name="returnrcpt_one_live_per_receipt",
            ),
        ]

    def __str__(self) -> str:
        return self.return_number

    @property
    def document_number(self) -> str:
        return self.return_number
