"""Invoice model with atomic per-fiscal-year sequential numbering.

Greek tax law (like most EU jurisdictions) requires invoices to be
numbered sequentially with no gaps within each fiscal year. This module
provides:

- :class:`InvoiceCounter`: a single-row-per-year allocation table that
  uses ``select_for_update`` to hand out the next number atomically,
  even under concurrent invoice creation. The counter is the only
  source of truth — callers should never derive numbers from
  ``Invoice.objects.count()``.

- :class:`Invoice`: a read-mostly archive row linked 1:1 to an Order.
  Holds the rendered PDF (private storage, never publicly accessible),
  a cached ``vat_breakdown`` so re-rendering a 2022 invoice in 2026
  yields the same VAT table even if current rates changed, and
  ``seller_snapshot`` / ``buyer_snapshot`` so the invoice captures the
  parties at the time of issuance (tax law requires the invoice to
  reflect reality at issue time, not "latest" edits).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any, ClassVar, Self, override

from django.conf import settings
from django.contrib.postgres.indexes import BTreeIndex
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from djmoney.models.fields import MoneyField

from core.fields.url import WebURLField
from core.models import TimeStampMixinModel, UUIDModel
from order.enum.status import OrderStatus
from tenant.storage import (
    TenantPrivateFileSystemStorage,
)
lazy from order.accounting.mydata.types import (
    ERROR_DUPLICATE_UID,
    ERROR_NO_ANSWER,
)
lazy from order.models.order import Order

INVOICE_NUMBER_FORMAT = "INV-{year}-{number:06d}"


class MyDataStatus(models.TextChoices):
    """State of the invoice's myDATA (IAPR/ΑΑΔΕ) submission lifecycle.

    Mirrors the AADE response-state conventions:
    - ``NOT_SENT``: initial / myDATA disabled / never attempted.
    - ``PENDING``: queued for submission (task scheduled).
    - ``SUBMITTED``: request sent, awaiting AADE response.
    - ``CONFIRMED``: MARK assigned, PDF regenerated with MARK + QR.
    - ``REJECTED``: AADE returned a terminal ``ValidationError`` /
      ``XMLSyntaxError`` — customer PDF is still the pre-transmission
      version and ops must intervene (fix master data, regenerate).
    - ``CANCELED``: AADE holds it canceled, with the 9-series MARK of that in
      ``mydata_cancellation_mark`` unless AADE only said so and never listed one
      (error 251); or AADE never had it, and it was withdrawn (no MARK at all).
    """

    NOT_SENT = "NOT_SENT", _("Not sent")
    PENDING = "PENDING", _("Pending submission")
    SUBMITTED = "SUBMITTED", _("Submitted")
    CONFIRMED = "CONFIRMED", _("Confirmed (MARK assigned)")
    REJECTED = "REJECTED", _("Rejected")
    CANCELED = "CANCELED", _("Canceled in myDATA")


def _private_invoice_storage() -> Any:
    """Return the per-tenant private storage backend for invoice files.

    ``FileField`` evaluates this callable ONCE, at model-class
    definition time (no tenant bound). Returning a storage whose
    location is resolved eagerly here would therefore partition every
    tenant's invoices under the public schema for the process lifetime;
    returning ``TenantPrivateFileSystemStorage`` — whose location is a
    property — defers the per-tenant partitioning to each file
    operation instead. The private tree lives outside every public web
    root, so ``{PRIVATE_MEDIA_ROOT}/{schema}/`` is a defence-in-depth
    boundary on top of the authenticated ``invoice_download`` view.
    """
    return TenantPrivateFileSystemStorage()


def _invoice_upload_to(instance: Invoice, filename: str) -> str:
    """Path under private storage: ``invoices/{year}/{invoice_number}.pdf``.

    Keeps invoices partitioned per year so archival (or later GDPR
    scrubbing of anonymised buyer data) can operate on a stable prefix.
    """
    year = (
        instance.issue_date.year if instance.issue_date else timezone.now().year
    )
    base = instance.invoice_number or f"pending-{instance.pk or 'new'}"
    return f"invoices/{year}/{base}.pdf"


class InvoiceCounter(models.Model):
    """One row per fiscal year; ``next_number`` is incremented atomically.

    This is intentionally NOT the same as ``Invoice.objects.count() + 1``
    because deletions/gaps would otherwise skew the sequence. Having a
    dedicated counter also lets ops bump the starting number (e.g.
    reserving ``INV-2026-000001..100`` for legacy imports) by editing
    one row rather than faking Invoice rows.
    """

    year = models.PositiveIntegerField(_("Year"), unique=True)
    next_number = models.PositiveIntegerField(_("Next Number"), default=1)

    class Meta(TypedModelMeta):
        verbose_name = _("Receipt Counter")
        verbose_name_plural = _("Receipt Counters")

    def __str__(self) -> str:
        return gettext("%(year)s: next number %(number)s") % {
            "year": self.year,
            "number": self.next_number,
        }

    @classmethod
    def allocate(cls, year: int) -> str:
        """Atomically reserve the next invoice number for ``year``.

        Uses ``select_for_update`` so concurrent transactions block on
        the row lock rather than racing. The returned string follows
        ``INVOICE_NUMBER_FORMAT`` so callers don't need to format it
        themselves.
        """
        with transaction.atomic():
            counter, _created = cls.objects.select_for_update().get_or_create(
                year=year, defaults={"next_number": 1}
            )
            number = counter.next_number
            counter.next_number = number + 1
            counter.save(update_fields=["next_number"])
        return INVOICE_NUMBER_FORMAT.format(year=year, number=number)


def held_by_aade_q() -> models.Q:
    """The documents (:class:`MyDataRegistration`) AADE registered, or may
    have: a send of theirs has no answer that decides it, or AADE answered that
    it holds the uid (228) and its MARK was not found. The canceled ones are
    the caller's to leave out."""
    return (
        models.Q(mydata_mark__isnull=False)
        | models.Q(mydata_unanswered_since__isnull=False)
        | models.Q(
            mydata_status=MyDataStatus.SUBMITTED,
            mydata_error_code__in=["", ERROR_NO_ANSWER],
        )
        | models.Q(mydata_error_code=ERROR_DUPLICATE_UID)
    )


def open_cancel_index(name: str) -> BTreeIndex:
    """What the sweep reads every few minutes of a kind of document: the few
    whose cancel has no answer."""
    return BTreeIndex(
        fields=["updated_at"],
        condition=models.Q(mydata_cancel_unanswered_at__isnull=False),
        name=name,
    )


class MyDataRegistration(models.Model):
    """The AADE registration of a document the platform issues over the ERP
    channel: the fields every myDATA document carries, shared by the retail
    receipt (:class:`Invoice`, 11.1), the retail credit document
    (:class:`RetailCredit`, 11.4) and the receipt of a parcel that came back
    (:class:`~order.models.return_receipt.ReturnReceipt`, 10.2).

    Populated after transmission to AADE. All fields are read-only; the
    write paths live exclusively in ``order.accounting.mydata`` (submit / cancel).
    """

    #: Whether the document has a PDF (``document_file``) for the customer.
    keeps_pdf: ClassVar[bool] = True

    mydata_status = models.CharField(
        _("myDATA Status"),
        max_length=20,
        choices=MyDataStatus.choices,
        default=MyDataStatus.NOT_SENT,
        help_text=_(
            "Lifecycle state of the document's AADE myDATA submission. "
            "NOT_SENT is the resting state before it is submitted."
        ),
    )
    mydata_invoice_type = models.CharField(
        _("myDATA Invoice Type"),
        max_length=10,
        blank=True,
        default="",
        help_text=_(
            "AADE invoiceType code: 11.1 (retail receipt), 11.4 (retail "
            "credit document) or 10.2 (return receipt)."
        ),
    )
    mydata_series = models.CharField(
        _("myDATA Series"),
        max_length=50,
        blank=True,
        default="",
        help_text=_(
            "AADE ``series`` field — the alphanumeric part of the "
            "document's unique identifier within the issuer's register."
        ),
    )
    mydata_aa = models.PositiveIntegerField(
        _("myDATA Serial Number (aa)"),
        null=True,
        blank=True,
        help_text=_(
            "AADE ``aa`` field — strictly-increasing integer within "
            "``(series, year)``. Must be gapless per Greek tax law."
        ),
    )
    mydata_uid = models.CharField(
        _("myDATA UID"),
        max_length=64,
        blank=True,
        default="",
        help_text=_(
            "Deterministic SHA-1 fingerprint of (issuer VAT | year | "
            "branch | invoiceType | series | aa). Sent as the request's "
            "``uid`` so retries dedupe against AADE error 228."
        ),
    )
    mydata_mark = models.BigIntegerField(
        _("myDATA MARK"),
        null=True,
        blank=True,
        unique=True,
        help_text=_(
            "15-digit registration number assigned by AADE. This is "
            "the legally-authoritative identifier — printed on the PDF."
        ),
    )
    mydata_authentication_code = models.CharField(
        _("myDATA Authentication Code"),
        max_length=128,
        blank=True,
        default="",
        help_text=_(
            "Short hash AADE generates alongside the MARK; part of the "
            "``qr_url`` query string. Populated only via licensed "
            "provider channels (kept for forward compatibility)."
        ),
    )
    mydata_qr_url = WebURLField(
        _("myDATA QR URL"),
        max_length=500,
        blank=True,
        default="",
        help_text=_(
            "AADE-returned URL for the PDF QR code. NEVER synthesise — "
            "AADE changes the query-string parameters between schema "
            "versions; always store the string they return verbatim."
        ),
    )
    mydata_cancellation_mark = models.BigIntegerField(
        _("myDATA Cancellation MARK"),
        null=True,
        blank=True,
        help_text=_(
            "9-series MARK returned by a successful ``CancelInvoice`` "
            "call — proves the cancellation registered."
        ),
    )
    mydata_error_code = models.CharField(
        _("myDATA Error Code"),
        max_length=10,
        blank=True,
        default="",
        help_text=_(
            "Numeric AADE ``errorCode`` from the most recent failed "
            "submission (e.g. 101 XML syntax, 216/217 VAT "
            "category). Empty when last attempt succeeded."
        ),
    )
    mydata_error_message = models.TextField(
        _("myDATA Error Message"),
        blank=True,
        default="",
        help_text=_("Human-readable message that accompanied the error code."),
    )
    mydata_submitted_at = models.DateTimeField(
        _("myDATA Submitted At"),
        null=True,
        blank=True,
        help_text=_(
            "Timestamp of the first transmission attempt — preserved "
            "across retries so reporting reflects the original send time."
        ),
    )
    mydata_sent_at = models.DateTimeField(
        _("myDATA Sent At"),
        null=True,
        blank=True,
        help_text=_(
            "When the latest send to AADE began. A send with no answer on "
            "record still runs until this is older than the retry delay, "
            "whatever else touched the document since."
        ),
    )
    mydata_send_deadline = models.DateTimeField(
        _("myDATA Send Deadline"),
        null=True,
        blank=True,
        help_text=_(
            "The latest moment a send of this document may still register "
            "at AADE: each send moves it to its own start plus the window "
            "the store's settings gave it then, never back. Until it passes "
            "a send with no answer is in flight, and a lookup that finds "
            "nothing decides nothing."
        ),
    )
    mydata_unanswered_since = models.DateTimeField(
        _("myDATA Unanswered Since"),
        null=True,
        blank=True,
        help_text=_(
            "When the earliest send AADE has not decided began: it may "
            "hold the document from then on. Kept through later errors, "
            "cleared when AADE answers a send (registered, or 228) or a "
            "lookup finds the document or finds nothing."
        ),
    )
    mydata_cancel_unanswered_at = models.DateTimeField(
        _("myDATA Cancel Unanswered At"),
        null=True,
        blank=True,
        help_text=_(
            "When the latest cancel of this document was sent of which it is "
            "not known what became: AADE may hold it canceled. Cleared when "
            "AADE answers a cancel, a lookup finds the cancellation or finds "
            "none, or staff say that the document stands."
        ),
    )
    cancel_held_for_staff_at = models.DateTimeField(
        _("Cancel Held For Staff At"),
        null=True,
        blank=True,
        help_text=_(
            "When the platform stopped asking myDATA about a cancel of this "
            "document: myDATA does not show it to the store, so its state "
            "there is unknown. The order's history tells staff what to do."
        ),
    )
    cancel_asks_failed_since = models.DateTimeField(
        _("Cancel Asks Failed Since"),
        null=True,
        blank=True,
        help_text=_(
            "When the first question to myDATA about a cancel of this "
            "document failed: myDATA refused the store's credentials, or did "
            "not list the document. Cleared when myDATA answers one, or the "
            "document is left to staff."
        ),
    )
    mydata_confirmed_at = models.DateTimeField(
        _("myDATA Confirmed At"),
        null=True,
        blank=True,
        help_text=_("Timestamp AADE assigned the MARK."),
    )

    class Meta(TypedModelMeta):
        abstract = True

    def has_open_cancel(self) -> bool:
        """Whether a cancel of it was sent and what became of it is not known.
        Nothing acts on it meanwhile (``order.accounting.open_cancel``)."""
        return self.mydata_cancel_unanswered_at is not None

    def has_mydata_mark(self) -> bool:
        """True when AADE has assigned a MARK — i.e. the invoice is
        legally registered and the PDF should embed MARK + QR."""
        return bool(self.mydata_mark) and bool(self.mydata_qr_url)


class InvoiceQuerySet(models.QuerySet["Invoice"]):
    def in_force(self) -> Self:
        """The one receipt of each order that its documents go by
        (``Order.invoice``): no other took its place."""
        return self.filter(superseded_at__isnull=True)

    def of(self, order: Order) -> Invoice | None:
        """The receipt of *order* in force, read now, or ``None``."""
        return self.in_force().filter(order=order).first()

    def declaring_a_movement(self) -> Self:
        """The receipts AADE holds as movement documents in force: registered
        with movement indication, and neither canceled nor set aside to be
        canceled (whether one of those stands is decided by the courier's
        answer, ``tasks.credit_receipts.settle_canceled_receipt``)."""
        return self.filter(
            mydata_mark__isnull=False,
            mydata_status=MyDataStatus.CONFIRMED,
            cancel_requested_at__isnull=True,
        ).exclude(movement={})

    def transmission_failed(self) -> Self:
        """Receipts whose parcel left while myDATA did not answer: the send
        failed in transit and AADE has registered no MARK yet. They are sent
        again, with AADE's loss-of-connection indication, until registered;
        a refused or canceled receipt waits for nothing."""
        return self.filter(
            transmission_failed_at__isnull=False, mydata_mark__isnull=True
        ).exclude(
            mydata_status__in=[MyDataStatus.REJECTED, MyDataStatus.CANCELED]
        )

    def cancel_overdue(self) -> Self:
        """Receipts of orders canceled before their parcel left whose
        cancellation in myDATA is still not done
        ``MYDATA_RETRY_AFTER_MINUTES`` after it was asked for. One waits for
        myDATA to answer, or for staff (myDATA refused the receipt or the
        store's credentials, and its order's notes say so)."""
        return self.filter(
            cancel_requested_at__isnull=False,
            cancel_requested_at__lte=timezone.now()
            - timedelta(minutes=settings.MYDATA_RETRY_AFTER_MINUTES),
        ).exclude(mydata_status=MyDataStatus.CANCELED)


class InvoiceManager(models.Manager["Invoice", InvoiceQuerySet]):
    _queryset_class = InvoiceQuerySet

    def in_force(self) -> InvoiceQuerySet:
        return self.get_queryset().in_force()

    def of(self, order: Order) -> Invoice | None:
        return self.get_queryset().of(order)

    def declaring_a_movement(self) -> InvoiceQuerySet:
        return self.get_queryset().declaring_a_movement()

    def transmission_failed(self) -> InvoiceQuerySet:
        return self.get_queryset().transmission_failed()

    def cancel_overdue(self) -> InvoiceQuerySet:
        return self.get_queryset().cancel_overdue()


class Invoice(TimeStampMixinModel, UUIDModel, MyDataRegistration):
    """A retail receipt (myDATA 11.1) of an order.

    An order has one in force (:meth:`InvoiceQuerySet.in_force`,
    ``Order.invoice``), and those before it: one that was canceled in myDATA
    and that staff had replaced (``order.tasks.receipts.issue_receipt_for_staff``),
    and one credited or canceled whose sale was put back
    (``order.lifecycle.kept_goods``). Each stays as AADE holds it.

    The class keeps its name from when it also carried B2B invoices; the
    platform no longer issues those (``order.accounting.mydata.types``).

    Once ``document_file`` is populated we treat this row as final —
    regenerating requires deleting the Invoice and its counter entry,
    which breaks sequential numbering and must be done deliberately.
    """

    order = models.ForeignKey(
        "order.Order",
        related_name="receipts",
        on_delete=models.PROTECT,
        verbose_name=_("Order"),
    )
    invoice_number = models.CharField(
        _("Invoice Number"),
        max_length=32,
        unique=True,
        help_text=_(
            "Sequential identifier in the form ``INV-{YEAR}-{NNNNNN}``. "
            "Gaps are not allowed by Greek tax law."
        ),
    )
    issue_date = models.DateField(
        _("Issue Date"),
        default=timezone.localdate,
        help_text=_(
            "Fiscal date of issue. Immutable once the invoice is "
            "rendered — used for sequential numbering and reporting."
        ),
    )
    document_file = models.FileField(
        _("Document File"),
        upload_to=_invoice_upload_to,
        storage=_private_invoice_storage,
        blank=True,
        null=True,
        help_text=_(
            "The rendered PDF. Stored in per-tenant private storage — "
            "customer access goes through ``OrderViewSet.invoice_download`` "
            "(streamed through Django auth); the private tree lives "
            "outside every public web root as a defence in depth."
        ),
    )
    subtotal = MoneyField(
        _("Subtotal (excl. VAT)"),
        max_digits=11,
        decimal_places=2,
        default=0,
    )
    total_vat = MoneyField(
        _("Total VAT"),
        max_digits=11,
        decimal_places=2,
        default=0,
    )
    # ``db_default`` as well as ``default``: Django drops the column
    # default straight after ADD COLUMN unless the field declares one,
    # and migrations run BEFORE the new image rolls (Argo PreSync), so
    # the pods still on the old code would INSERT an invoice without
    # these columns and hit a not-null violation. Same trap as
    # ``Tenant.is_protected``.
    shipping = MoneyField(
        _("Shipping"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=Decimal(0),
    )
    payment_fee = MoneyField(
        _("Payment Method Fee"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=Decimal(0),
    )
    discount = MoneyField(
        _("Discount"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=Decimal(0),
        help_text=_(
            "Informational only — the line values are already net of the "
            "allocation, so this never enters the total arithmetic."
        ),
    )
    total = MoneyField(
        _("Total (incl. VAT)"),
        max_digits=11,
        decimal_places=2,
        default=0,
    )
    vat_breakdown = models.JSONField(
        _("VAT Breakdown"),
        default=list,
        help_text=_(
            "Cached list of ``{rate, subtotal, vat, gross}`` rows — "
            "frozen at issue time so re-rendering the invoice always "
            "yields the same VAT table even if product rates change."
        ),
    )
    seller_snapshot = models.JSONField(
        _("Seller Snapshot"),
        default=dict,
        help_text=_("Seller name / VAT ID / address captured at issue time."),
    )
    buyer_snapshot = models.JSONField(
        _("Buyer Snapshot"),
        default=dict,
        help_text=_(
            "Buyer name / email / billing address captured at issue time."
        ),
    )
    movement = models.JSONField(
        _("Movement"),
        default=dict,
        db_default={},
        blank=True,
        help_text=_(
            "The movement indication the receipt was sent to myDATA with: "
            "dispatch date, loading and delivery address, and the goods "
            "that move with their quantities. Empty for a receipt without "
            "one (an order that does not move through a carrier)."
        ),
    )
    transmission_failed_at = models.DateTimeField(
        _("Parcel Left Unregistered At"),
        null=True,
        blank=True,
        help_text=_(
            "When the parcel left while the receipt, which carries a "
            "movement indication, was not registered because myDATA did "
            "not answer. From then on it is sent with AADE's "
            "loss-of-connection indication (transmissionFailure 3) until "
            "it is registered."
        ),
    )
    cancel_requested_at = models.DateTimeField(
        _("Cancel Requested At"),
        null=True,
        blank=True,
        help_text=_(
            "When the order was canceled before its parcel left the store: "
            "the receipt, never handed to the customer, is canceled in "
            "myDATA instead of credited, unless the courier could not stop "
            "the parcel."
        ),
    )
    superseded_at = models.DateTimeField(
        _("Replaced by another receipt at"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When another receipt took the place of this one: it was canceled "
            "in myDATA, or credited as the order closed though the customer "
            "had kept the goods. Empty for the receipt in force."
        ),
    )
    currency = models.CharField(
        _("Currency"),
        max_length=10,
        default=settings.DEFAULT_CURRENCY,
    )

    objects: InvoiceManager = InvoiceManager()

    class Meta(TypedModelMeta):
        verbose_name = _("Receipt")
        verbose_name_plural = _("Receipts")
        ordering = ["-issue_date", "-invoice_number"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            BTreeIndex(fields=["issue_date"], name="invoice_issue_date_ix"),
            BTreeIndex(
                fields=["invoice_number"], name="invoice_invoice_number_ix"
            ),
            BTreeIndex(
                fields=["mydata_status"], name="invoice_mydata_status_ix"
            ),
            open_cancel_index("invoice_open_cancel_ix"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["order"],
                condition=models.Q(superseded_at__isnull=True),
                name="invoice_one_in_force_per_order",
            ),
        ]

    def __str__(self) -> str:
        return self.invoice_number

    @property
    def document_number(self) -> str:
        return self.invoice_number

    @property
    def order_id_display(self) -> int | None:
        return self.order_id

    def has_document(self) -> bool:
        """True when the PDF has been generated and stored."""
        return bool(self.document_file and self.document_file.name)

    @override
    def has_open_cancel(self) -> bool:
        """Or it was set aside to be canceled, and was not yet
        (``receipt_rules.hold_receipt_for_cancel``)."""
        return super().has_open_cancel() or (
            self.cancel_requested_at is not None
            and self.mydata_status != MyDataStatus.CANCELED
        )

    def awaits_the_parcel(self) -> bool:
        """True for a receipt that is not handed to the customer yet
        because its parcel has not left: one with movement indication, so
        that an order canceled meanwhile can have it canceled in myDATA,
        which AADE allows only for a document never used (Α.1138/2020
        annex).

        A receipt set aside for that cancel (``cancel_requested_at``)
        waits whatever it carries (``receipt_rules.hold_receipt_for_cancel``).
        Once a canceled order's receipt stands (the courier could not stop
        the parcel, AADE refused the cancel) it no longer waits, and
        reaches the customer with its credit."""

        order = self.order
        if order.shipped_at is not None:
            return False
        if self.cancel_requested_at is not None:
            return True
        return bool(self.movement) and order.status != OrderStatus.CANCELED

    def is_deliverable(self) -> bool:
        """True when the receipt may reach the customer: AADE registered it
        (CONFIRMED, with its MARK), no cancel of it is open, its PDF is
        stored, and the parcel it moves with has left
        (:meth:`awaits_the_parcel`). A receipt that is pending, rejected or
        cancelled is not a valid tax document, so it is never offered for
        download."""
        return (
            self.mydata_status == MyDataStatus.CONFIRMED
            and self.mydata_mark is not None
            and not self.has_open_cancel()
            and self.has_document()
            and not self.awaits_the_parcel()
        )
