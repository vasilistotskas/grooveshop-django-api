"""Where a refund (or a returned chargeback) sits on the receipt's VAT rates.

A retail credit document (myDATA 11.4) must credit exactly the VAT rates its
refund belongs to, and AADE cannot check it against the receipt it credits
(an 11.4 may not carry ``correlatedInvoices``, error 205), so the platform's
own books are the only guard. They used to be a prediction: a credit was
spread over the rates when it was ISSUED, in whatever order the refunds
happened to settle, so a refund claimed earlier could find its room taken.

Now the split is an invariant stored when the money is CLAIMED, under the
order lock. Every source of a credit owns its rows here:

* a refund attempt (a share of a refund, claimed before the provider is
  called): the rates of the lines it pays for, or, for a bare (goodwill)
  amount, the amount spread over the headroom left at that moment;
* a booked refund ledger row no attempt claimed (a provider's own webhook, a
  dashboard refund): spread over the headroom left when it was booked;
* a staff decision that a lost dispute's goods came back: the chargeback
  spread over the headroom at the decision, capped to it.

The credit document is issued from these rows only, so the order credits are
issued in cannot change them (``order.accounting.credit_documents``), and the headroom
a new claim must fit in is a plain sum (``order.accounting.credit_allocation``).
"""

from __future__ import annotations

from typing import Self

from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from djmoney.models.fields import MoneyField

from order.accounting.taxation import ChargeKind
from order.models.refund_attempt import RefundAttemptStatus


class CreditAllocationQuerySet(models.QuerySet["CreditAllocation"]):
    def _live(self) -> Self:

        return self.exclude(
            refund_attempt__status=RefundAttemptStatus.DECLINED
        ).exclude(decision__goods_returned=False)

    def once_counting(self) -> Self:
        """:meth:`counting`, and the rows that did until their goods were sold
        again: what counted in a month that is over."""
        return self.filter(amount__gt=0)._live()

    def counting(self) -> Self:
        """Rows that hold room on the receipt: those of a source that was
        not declined, and of a decision that the goods came back, whose goods
        were not sold again since. The ``points`` part of a row is no room
        (:meth:`holding`)."""
        return self.once_counting().filter(sold_again_at__isnull=True)

    def holding(self) -> Self:
        """Rows that hold their line's value: :meth:`counting`, plus the
        rows of a refund by lines that are only points (a discount the
        receipt never held, so no room, but value the line has had back)."""
        return self.filter(
            models.Q(amount__gt=0) | models.Q(points__gt=0),
            sold_again_at__isnull=True,
        )._live()


class CreditAllocationManager(
    models.Manager["CreditAllocation", CreditAllocationQuerySet]
):
    _queryset_class = CreditAllocationQuerySet

    def once_counting(self) -> CreditAllocationQuerySet:
        return self.get_queryset().once_counting()

    def counting(self) -> CreditAllocationQuerySet:
        return self.get_queryset().counting()

    def holding(self) -> CreditAllocationQuerySet:
        return self.get_queryset().holding()


class CreditAllocation(models.Model):
    """One VAT rate's share of one credit source, gross.

    Exactly one of ``refund_attempt``, ``refund`` and ``decision`` is set
    (a database constraint). ``item``, ``quantity``, ``line_claimed`` and
    ``line_carried`` are set on the pieces of a refund by lines. The last
    three are what the whole request asked and claimed of the line, the same
    on every row of it and never changed afterwards, whatever becomes of its
    shares: they decide which units the refund has paid for
    (``order.refunds.refund_lines.paid_units``). ``moved_at`` is when the
    money moved (the refund was booked, the value returned, the decision
    made); empty while the claim is in flight, when it counts as moving now.
    A receipt already nets what moved before it was created, so only rows
    that move at or after it hold room on it.

    The contract, exactly: a source with NO row is not decided yet, and
    owes no credit until it is (a source booked while a claim still PENDING
    holds the room; every write path and the periodic task decide it, oldest
    first, once that claim resolves). A source with a row of amount ZERO was
    decided and owes nothing: the part of a refund that gives a duplicate
    payment back, a share fully reversed, an order with nothing taxable, or
    a source the receipt has no room for because settled sources and issued
    credits took it (which the order's history says once). A zero row holds
    no room (:meth:`CreditAllocationQuerySet.counting`).

    ``sold_again_at``: the customer kept the goods and paid for them in cash
    (``order.lifecycle.kept_goods``), and this row gave back another payment.
    It stays, because the months it was counted in are over; the order's sale
    is a new one and owes nothing for it.
    """

    id = models.BigAutoField(primary_key=True)
    order = models.ForeignKey(
        "order.Order",
        related_name="credit_allocations",
        on_delete=models.CASCADE,
        verbose_name=_("Order"),
    )
    refund_attempt = models.ForeignKey(
        "order.RefundAttempt",
        related_name="allocations",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        verbose_name=_("Refund attempt"),
    )
    refund = models.ForeignKey(
        "order.PaymentTransaction",
        related_name="allocations",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        verbose_name=_("Refund"),
        help_text=_(
            "A booked refund no attempt claimed (the provider's webhook)."
        ),
    )
    decision = models.ForeignKey(
        "order.ChargebackDecision",
        related_name="allocations",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        verbose_name=_("Chargeback decision"),
    )
    kind = models.CharField(
        _("Kind"),
        max_length=16,
        choices=ChargeKind.choices,
        blank=True,
        default="",
        db_default="",
        help_text=_("Goods or shipping for a refund by lines; empty else."),
    )
    item = models.ForeignKey(
        "order.OrderItem",
        related_name="credit_allocations",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        verbose_name=_("Order line"),
    )
    rate = models.DecimalField(_("VAT rate"), max_digits=5, decimal_places=2)
    quantity = models.PositiveIntegerField(
        _("Quantity"),
        default=0,
        db_default=0,
        help_text=_(
            "Units of the line the refund asked for, the same on each of its "
            "rows: count them once per refund."
        ),
    )
    amount = MoneyField(
        _("Amount"),
        max_digits=11,
        decimal_places=2,
        help_text=_("Gross, VAT included."),
    )
    points = models.DecimalField(
        _("Points"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
        help_text=_(
            "Of a refund by lines, the part of the line's value that went "
            "back as loyalty points: a discount, so no room on the receipt "
            "and no credit, but value the line has had back."
        ),
    )
    line_claimed = models.DecimalField(
        _("Claimed for the line"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
        help_text=_(
            "Of a refund by lines, what the whole refund claimed for the "
            "line, the same on each of its rows: a refund that holds less "
            "has not paid for all its units."
        ),
    )
    line_carried = models.DecimalField(
        _("Carried to the line"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
        help_text=_(
            "Of a refund by lines, what earlier refunds of the line had "
            "already paid towards its units, the same on each of its rows."
        ),
    )
    moved_at = models.DateTimeField(
        _("Moved at"),
        null=True,
        blank=True,
        help_text=_("When the money moved; empty while it is in flight."),
    )
    uncovered_acknowledged_at = models.DateTimeField(
        _("Uncovered acknowledged at"),
        null=True,
        blank=True,
        help_text=_(
            "When staff acknowledged the uncovered part; it is then left "
            "out of the store dashboard alert."
        ),
    )
    understated_acknowledged_at = models.DateTimeField(
        _("Understated acknowledged at"),
        null=True,
        blank=True,
        help_text=_(
            "When staff acknowledged the understated receipt; it is then "
            "left out of the store dashboard alert."
        ),
    )
    sold_again_at = models.DateTimeField(
        _("Sold again at"),
        null=True,
        blank=True,
        help_text=_(
            "When the goods this source returned were sold to the customer "
            "again (the sale was put back): it holds nothing of the order's "
            "sale from then on."
        ),
    )
    goods_claimed = models.DecimalField(
        _("Goods claimed"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
        help_text=_(
            "What the source returned of goods before any reversal of it "
            "by the provider (what it owed after the duplicate payment); "
            "set on one row of the source."
        ),
    )
    uncovered = models.DecimalField(
        _("Uncovered"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
        help_text=_(
            "The part of the source's money that moved but that the receipt "
            "had no room to credit; set on one row of the source."
        ),
    )

    understated = models.DecimalField(
        _("Understated"),
        max_digits=11,
        decimal_places=2,
        default=0,
        db_default=0,
        help_text=_(
            "Goods the receipt is short of: a refund it was issued net of "
            "was reported failed by the provider afterwards; set on one row "
            "of the source."
        ),
    )

    objects: CreditAllocationManager = CreditAllocationManager()

    class Meta(TypedModelMeta):
        verbose_name = _("Credit allocation")
        verbose_name_plural = _("Credit allocations")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gte=0),
                name="credit_allocation_amount_not_negative",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        refund_attempt__isnull=False,
                        refund__isnull=True,
                        decision__isnull=True,
                    )
                    | models.Q(
                        refund_attempt__isnull=True,
                        refund__isnull=False,
                        decision__isnull=True,
                    )
                    | models.Q(
                        refund_attempt__isnull=True,
                        refund__isnull=True,
                        decision__isnull=False,
                    )
                ),
                name="credit_allocation_exactly_one_source",
            ),
        ]
        indexes = [
            models.Index(
                fields=["order", "moved_at"], name="credit_alloc_order_ix"
            ),
        ]

    def __str__(self) -> str:
        return gettext("%(amount)s at %(rate)s%% VAT") % {
            "amount": self.amount,
            "rate": self.rate,
        }
