from decimal import Decimal

from django import forms
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money
from unfold.forms import BaseDialogForm
from unfold.widgets import (
    UnfoldAdminDecimalFieldWidget,
    UnfoldAdminIntegerFieldWidget,
    UnfoldAdminSelectWidget,
    UnfoldAdminTextInputWidget,
    UnfoldBooleanSwitchWidget,
)

from admin.displays import (
    money,
)
from core.forms.choices import BLANK_CHOICE_LABEL
from order.checkout.discounts import discounted_line_gross
from order.enum.status import (
    RETURN_HANDLING_STATUSES,
)
from order.exceptions import PaymentError
from order.models.item import RESTOCK_REASON_MAX_LENGTH, OrderItem
from order.models.order import Order
from order.models.refund_attempt import RefundAttempt, RefundReason
from order.payments.payment_ledger import (
    REPAYMENT_REFERENCE_MAX_LENGTH,
    PaymentLedger,
    is_cash_collection,
)
from order.refunds.refund_lines import (
    covered_units,
    held_values,
    pending_request,
    plan_pieces,
)
from order.refunds.service import RefundService


class ReturnOrderForm(BaseDialogForm):
    """The "Return and refund" dialog of an order.

    Staff pick the lines that came back (and their units), whether the
    shipping goes back too, and a reason from the fixed list; the amount is
    what those lines were sold for (price, discount and VAT rate frozen on
    the line), so the credit document carries exactly their VAT rates
    (``RefundService.refund_order`` with ``lines``). Ticking "Put the units
    back in stock" restocks the same units once the refund is made.

    A goodwill refund, money back for no line, is the amount field instead
    (credited in proportion over the receipt's rates). Either way the
    figures are checked against the payment ledger by ``refund_order``
    itself, under the order lock: the dialog only offers them. The
    provider's money is paid back first, and what is beyond it goes back
    onto the gift cards and loyalty points the order paid with.
    """

    amount = forms.DecimalField(
        label=_("Goodwill amount"),
        max_digits=11,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
        widget=UnfoldAdminDecimalFieldWidget,
    )
    include_shipping = forms.BooleanField(
        label=_("Refund the shipping too"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
    )
    restock = forms.BooleanField(
        label=_("Put the returned units back in stock"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        help_text=_(
            "Only for goods that are fit to sell again. Recorded on the "
            "stock log with your name."
        ),
    )
    retry_pending = forms.BooleanField(
        label=_("Retry the pending refund"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
    )
    reason = forms.ChoiceField(
        label=_("Reason"),
        choices=[("", "---------"), *RefundReason.choices],
        widget=UnfoldAdminSelectWidget,
    )
    note = forms.CharField(
        label=_("Note"),
        max_length=200,
        required=False,
        widget=UnfoldAdminTextInputWidget,
        help_text=_("Recorded with the refund on the order's payment ledger."),
    )
    repayment_reference = forms.CharField(
        label=_("How it was paid back"),
        max_length=REPAYMENT_REFERENCE_MAX_LENGTH,
        required=False,
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "Cash collected on delivery is paid back by you, not through a "
            "provider. Give the bank transfer id or how else it was paid; "
            "required for that part of a refund."
        ),
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        self.order = Order.objects.get(pk=object_id) if object_id else None
        provider = (
            PaymentLedger.refundable(self.order) if self.order else Decimal(0)
        )
        stored = (
            PaymentLedger.stored_value_refundable(self.order)
            if self.order
            else Decimal(0)
        )
        self._offer_amount(provider, stored)
        self._offer_stalled()
        self._offer_retry()
        self._offer_lines(request)
        # Asked only where cash a courier collected can be paid back: there
        # is no provider to refund it, so staff say how they did.
        if not self._has_refundable_cash():
            del self.fields["repayment_reference"]

    def _offer_amount(self, provider: Decimal, stored: Decimal) -> None:
        amount = self.fields["amount"]
        if provider + stored <= 0:
            return
        amount.help_text = (
            _(
                "For a refund that is no line of the order. Up to "
                "%(refundable)s can still be refunded: %(provider)s "
                "through the payment provider, then %(stored)s back onto "
                "the gift cards and loyalty points the order paid with."
            )
            % {
                "refundable": money(provider + stored),
                "provider": money(provider),
                "stored": money(stored),
            }
            if stored > 0
            else _(
                "For a refund that is no line of the order. Up to "
                "%(refundable)s can still be refunded."
            )
            % {"refundable": money(provider)}
        )

    def _offer_stalled(self) -> None:
        """A gift card and points return of a bare amount that stopped
        before it finished is finished by refunding its own amount, so that
        is the amount offered (``RefundService._attempts_to_resume``). The
        shares of a refund by lines are finished by retrying the request
        (``_offer_retry``), never by an amount."""
        stalled = (
            RefundAttempt.objects.stalled()
            .filter(order=self.order, request_id__isnull=True)
            .order_by("created_at", "id")
            .first()
            if self.order
            else None
        )
        if stalled is None:
            return
        amount = self.fields["amount"]
        amount.initial = stalled.amount.amount
        amount.help_text = _(
            "A return of %(amount)s onto gift cards and loyalty points "
            "stopped before it finished. Refunding this amount finishes "
            "it; nothing is given back twice."
        ) % {"amount": money(stalled.amount.amount)}

    def _offer_retry(self) -> None:
        """A refund by lines whose provider call has an unknown outcome is
        retried from here, under the same idempotency keys, never as a new
        refund (which could pay its lines twice)."""
        self.pending = (
            pending_request(self.order) if self.order is not None else None
        )
        if self.pending is None:
            del self.fields["retry_pending"]
            return
        # Offered only where the locked path would resume it: a provider
        # that forgets keys, an overdue attempt and cash are never called
        # again, so staff are pointed to the reason instead.
        why = RefundService.unresumable_reason(self.pending.shares)
        retry = self.fields["retry_pending"]
        if why is not None:
            retry.disabled = True
            retry.help_text = why
            return
        retry.help_text = _(
            "A refund of %(amount)s was sent to the payment provider and "
            "its result is not known yet. Retry it with the same key: the "
            "provider hands back the refund it already made instead of "
            "making another. Choose this on its own, without lines."
        ) % {"amount": money(self.pending.amount)}

    def _offer_lines(self, request) -> None:
        """One units field per line that has units left to refund, and the
        shipping when some of it is left. What a line has had back is the
        value its refund shares hold, not a count of units."""
        self.items: list[OrderItem] = []
        order = self.order
        if order is None:
            del self.fields["include_shipping"]
            del self.fields["restock"]
            return
        held = held_values(order)
        try:
            gross = discounted_line_gross(order, None)
        except ValueError:
            # Discount snapshots that do not add up (``heal_discount_allocation``
            # names the cure): no line can be valued, so only a goodwill
            # amount is offered, and ``refund_order`` says why if lines are
            # forced.
            del self.fields["include_shipping"]
            del self.fields["restock"]
            return
        for item in OrderItem.objects.filter(order=order).order_by(
            "sort_order", "pk"
        ):
            paid = held.goods.get(item.pk, Decimal(0))
            left = item.quantity - covered_units(
                gross[item.pk], item.quantity, paid
            )
            if left <= 0:
                continue
            self.items.append(item)
            self.fields[self.field_name(item)] = forms.IntegerField(
                label=item.product_name or _("Unnamed Product"),
                min_value=0,
                max_value=left,
                initial=0,
                required=False,
                widget=UnfoldAdminIntegerFieldWidget,
                help_text=_(
                    "Units still to refund: %(left)s of %(sold)s, %(value)s "
                    "left to refund (VAT %(rate)s%%)."
                )
                % {
                    "left": left,
                    "sold": item.quantity,
                    "value": money(gross[item.pk] - paid),
                    "rate": item.vat_rate,
                },
            )
        shipping_left = Decimal(order.shipping_price.amount) - sum(
            held.shipping.values(), Decimal(0)
        )
        if shipping_left <= 0:
            del self.fields["include_shipping"]
        else:
            self.fields["include_shipping"].help_text = _(
                "Shipping left to refund: %(shipping)s."
            ) % {"shipping": money(shipping_left)}
        if not (
            (self.items or self.pending is not None)
            and order.status in RETURN_HANDLING_STATUSES
            and request.user.has_perm("order.change_orderitem")
        ):
            del self.fields["restock"]

    @staticmethod
    def field_name(item: OrderItem) -> str:
        return f"quantity_{item.pk}"

    def retrying(self) -> bool:
        return bool(
            self.pending is not None
            and not self.fields["retry_pending"].disabled
            and self.cleaned_data.get("retry_pending")
        )

    def units(self) -> dict[int, int]:
        """Order line pk to the units staff ask to refund (zeros left out);
        the pending refund's own when it is retried."""
        if self.retrying():
            return dict(self.pending.request.units)
        return {
            item.pk: units
            for item in self.items
            if (units := self.cleaned_data.get(self.field_name(item)))
        }

    def shipping(self) -> bool:
        if self.retrying():
            return self.pending.request.include_shipping
        return bool(self.cleaned_data.get("include_shipping"))

    def lines(self) -> list[tuple[OrderItem, int]]:
        units = self.units()
        return [
            (item, units[item.pk])
            for item in OrderItem.objects.filter(pk__in=units).order_by("pk")
        ]

    def by_lines(self) -> bool:
        return bool(self.units()) or self.shipping()

    def requested_amount(self) -> Decimal | None:
        """What is asked for: the lines' value (the pending refund's amount
        when it is retried), or the goodwill amount."""
        if self.retrying():
            return self.pending.amount
        if self.order is not None and self.by_lines():
            return sum(
                (
                    piece.amount
                    for piece in plan_pieces(
                        self.order,
                        self.units(),
                        include_shipping=self.shipping(),
                        allow_empty=True,
                    )
                ),
                Decimal(0),
            )
        return self.cleaned_data.get("amount")

    def _has_refundable_cash(self) -> bool:
        return self.order is not None and any(
            is_cash_collection(balance.charge)
            for balance in PaymentLedger.balances(self.order)
        )

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        if self.retrying() and (
            cleaned.get("amount") is not None
            or cleaned.get("include_shipping")
            or any(
                self.cleaned_data.get(self.field_name(item))
                for item in self.items
            )
        ):
            raise forms.ValidationError(
                _(
                    "Retry the pending refund on its own: it repeats "
                    "exactly what was asked, so leave the lines, the "
                    "shipping and the goodwill amount empty."
                )
            )
        by_lines = self.by_lines()
        amount = cleaned.get("amount")
        if by_lines and amount is not None:
            raise forms.ValidationError(
                _(
                    "Choose lines to refund, or enter a goodwill amount, "
                    "not both."
                )
            )
        if not by_lines and amount is None:
            raise forms.ValidationError(
                _(
                    "Enter how many units of at least one line to refund, "
                    "or a goodwill amount."
                )
            )
        if by_lines:
            try:
                amount = self.requested_amount()
            except PaymentError as exc:
                raise forms.ValidationError(str(exc)) from exc
        if (
            by_lines
            and amount == 0
            and not (cleaned.get("restock") and not self.shipping())
        ):
            raise forms.ValidationError(
                _(
                    "The lines chosen are worth nothing, so there is "
                    "nothing to refund. Tick the restock option to put "
                    "them back in stock."
                )
            )
        if cleaned.get("restock") and self.retrying():
            self.add_error(
                "restock",
                _(
                    "Restock once the pending refund has been made, with "
                    '"Restock returned items".'
                ),
            )
        if cleaned.get("restock") and not by_lines:
            self.add_error(
                "restock",
                _("Choose the lines that came back to put them in stock."),
            )
        if cleaned.get("restock"):
            for item, units in self.lines():
                if units > item.net_quantity:
                    self.add_error(
                        "restock",
                        _(
                            "%(name)s: only %(left)s unit(s) are not back in "
                            "stock yet."
                        )
                        % {
                            "name": item.product_name,
                            "left": item.net_quantity,
                        },
                    )
        if (
            self.order is not None
            and amount is not None
            and amount > 0
            and "repayment_reference" in self.fields
            and not cleaned.get("repayment_reference")
            # A repeat that resumes a refund already claimed pays no new
            # cash share: it needs no word on how cash was paid back.
            and not RefundService.resumes_a_refund(
                self.order,
                Money(amount, self.order.amount_due.currency),
                retry_request_id=(
                    self.pending.request_id if self.retrying() else None
                ),
                by_lines=by_lines,
            )
            and any(
                is_cash_collection(charge)
                for charge, _share in PaymentLedger.plan_refund(
                    self.order,
                    Money(
                        min(amount, PaymentLedger.refundable(self.order)),
                        self.order.amount_due.currency,
                    ),
                )
            )
        ):
            self.add_error(
                "repayment_reference",
                _(
                    "Say how the cash was paid back: this refund returns "
                    "money collected on delivery."
                ),
            )
        return cleaned


class RecordRefundOutcomeForm(BaseDialogForm):
    """The "Record refund outcome" dialog of an order.

    Offers the order's provider refunds still PENDING that the automatic
    lookup could not decide (``RefundAttempt.objects.awaiting_staff()``): the
    provider was asked about them and could not decide, so staff look at the
    provider's dashboard and say what became of each. The service
    (``order.refunds.refund_reconciliation.record_outcome``) checks it all again
    under the order lock.
    """

    OUTCOME_SETTLED = "settled"
    OUTCOME_FAILED = "failed"

    attempt = forms.ModelChoiceField(
        label=_("Refund"),
        queryset=RefundAttempt.objects.none(),
        widget=UnfoldAdminSelectWidget,
    )
    outcome = forms.ChoiceField(
        label=_("What happened"),
        choices=[
            (OUTCOME_SETTLED, _("The refund was made")),
            (OUTCOME_FAILED, _("The refund was not made")),
        ],
        widget=UnfoldAdminSelectWidget,
    )
    reference = forms.CharField(
        label=_("Reference"),
        max_length=REPAYMENT_REFERENCE_MAX_LENGTH,
        required=False,
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "The payment provider's id of the refund, or for cash paid back "
            "by you the bank transfer id. Required when the refund was made."
        ),
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        self.fields["attempt"].queryset = (
            RefundAttempt.objects.awaiting_staff()
            .filter(order_id=object_id)
            .order_by("created_at", "id")
        )
        self.fields["attempt"].label_from_instance = lambda attempt: (
            f"{money(attempt.amount.amount)} "
            f"({attempt.created_at:%Y-%m-%d %H:%M})"
        )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("outcome") == self.OUTCOME_SETTLED and not cleaned.get(
            "reference"
        ):
            self.add_error(
                "reference",
                _("Enter the reference of the refund that was made."),
            )
        return cleaned


class ConfirmPaymentForm(BaseDialogForm):
    """The "Confirm payment received" dialog of a bank-transfer order."""

    amount = forms.DecimalField(
        label=_("Amount received"),
        max_digits=11,
        decimal_places=2,
        min_value=Decimal("0.01"),
        widget=UnfoldAdminDecimalFieldWidget,
        help_text=_("Exactly what the order costs."),
    )
    reference = forms.CharField(
        label=_("Bank transaction reference"),
        max_length=100,
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "The bank's id for the transfer. One transfer cannot pay two "
            "orders."
        ),
    )
    note = forms.CharField(
        label=_("Note"),
        max_length=150,
        required=False,
        widget=UnfoldAdminTextInputWidget,
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        order = (
            Order.objects.filter(pk=object_id).first() if object_id else None
        )
        if order is not None:
            self.fields["amount"].initial = order.amount_due.amount


class RestockReturnedForm(BaseDialogForm):
    """The "Restock returned items" dialog of an order.

    One quantity per line that still has units not put back, capped at
    what is left (``OrderItem.refunded_quantity`` counts what was). The
    caps only guide the staff member: ``OrderItem.refund`` checks them
    again under the line's lock, so a stale dialog cannot restock twice.
    """

    reason = forms.CharField(
        label=_("Reason"),
        max_length=RESTOCK_REASON_MAX_LENGTH,
        widget=UnfoldAdminTextInputWidget,
        help_text=_("Recorded on the stock log with your name."),
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        self.items = [
            item
            for item in OrderItem.objects.filter(order_id=object_id).order_by(
                "sort_order", "pk"
            )
            if item.net_quantity > 0
        ]
        for item in self.items:
            self.fields[self.field_name(item)] = forms.IntegerField(
                label=item.product_name or _("Unnamed Product"),
                min_value=0,
                max_value=item.net_quantity,
                initial=0,
                required=False,
                widget=UnfoldAdminIntegerFieldWidget,
                help_text=_("Returned and still to put back: %(left)s")
                % {"left": item.net_quantity},
            )

    @staticmethod
    def field_name(item: OrderItem) -> str:
        return f"quantity_{item.pk}"

    def quantities(self) -> dict[int, int]:
        """Item pk to the units staff ask to put back (zero rows left out)."""
        return {
            item.pk: quantity
            for item in self.items
            if (quantity := self.cleaned_data.get(self.field_name(item)))
        }

    def clean(self):
        cleaned = super().clean()
        if not self.errors and not self.quantities():
            raise forms.ValidationError(
                _("Enter how many units of at least one line came back.")
            )
        return cleaned


class ChargebackDecisionForm(BaseDialogForm):
    """The "Settle chargeback" dialog of an order: what became of the goods
    of a lost dispute. The decision applies to every chargeback of the
    order (``order.accounting.chargebacks.decide_chargebacks``)."""

    OUTCOME_RETURNED = "returned"
    OUTCOME_KEPT = "kept"

    outcome = forms.ChoiceField(
        label=_("What became of the goods?"),
        choices=[
            ("", BLANK_CHOICE_LABEL),
            (OUTCOME_RETURNED, _("The product was returned or not delivered")),
            (OUTCOME_KEPT, _("The customer kept the product")),
        ],
        widget=UnfoldAdminSelectWidget,
        help_text=_(
            "Returned or not delivered: the sale is reversed, and the "
            "receipt is credited (or issued net of the chargeback if it "
            "does not exist yet). Kept: the sale stands and nothing is "
            "credited."
        ),
    )

    @property
    def goods_returned(self) -> bool:
        return self.cleaned_data["outcome"] == self.OUTCOME_RETURNED
