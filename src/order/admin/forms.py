from decimal import Decimal
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import F
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money
from unfold.forms import BaseDialogForm
from unfold.widgets import (
    UnfoldAdminIntegerFieldWidget,
    UnfoldAdminSelectWidget,
    UnfoldAdminTextInputWidget,
    UnfoldBooleanSwitchWidget,
)
lazy from django.db.models import QuerySet
lazy from django_stubs_ext import StrOrPromise

from admin.displays import (
    money,
)
from core.forms.choices import BLANK_CHOICE_LABEL
from core.forms.numbers import TypedDecimalField, TypedIntegerField
from order import edit_rules
from order.checkout.discounts import discounted_line_gross
from order.couriers import linked_couriers, parcel_number
from order.enum.status import (
    RETURN_HANDLING_STATUSES,
    OrderStatus,
)
from order.enum.withdrawal import OrderWithdrawalStatus
from order.exceptions import PaymentError
from order.lifecycle import next_steps
from order.models.item import RESTOCK_REASON_MAX_LENGTH, OrderItem
from order.models.order import Order
from order.models.refund_attempt import RefundAttempt, RefundReason
from order.models.withdrawal import OrderWithdrawal, OrderWithdrawalItem
from order.payments.payment_ledger import (
    REPAYMENT_REFERENCE_MAX_LENGTH,
    PaymentLedger,
    is_cash_collection,
)
from order.payments.stored_value import StoredValues
from order.refunds.claim import RefundClaim
from order.refunds.refund_lines import (
    NO_UNITS,
    PendingRequest,
    held_shipping,
    paid_units,
    pending_request,
    plan_pieces,
    statement_refund_room,
)
from order.refunds.resume import RefundResume
from shipping.followed_parcel import cash_to_come

#: The choice of the statement select that says the units are for no
#: statement.
NO_STATEMENT = "none"
#: The prefix of a dialog's per-line units field (``quantity_<line pk>``).
LINE_FIELD_PREFIX = "quantity_"


class OrderChangeForm(forms.ModelForm):
    """The order's change form, answering to ``order.edit_rules``.

    A required field that was cleared (the street, the city, the postcode)
    is refused by its form field before ``Order.clean()`` sees the order,
    and the candidate it then judges still holds the stored value. The
    lock on such a field is judged here, so its message and code win over
    "This field is required.".
    """

    def clean(self):
        cleaned = super().clean()
        cleared = [
            field
            for field, errors in self.errors.as_data().items()
            if field in edit_rules.DELIVERY_FIELDS
            and any(error.code == "required" for error in errors)
        ]
        locked = edit_rules.locked_field_errors(
            self.instance, dict.fromkeys(cleared, "")
        )
        for field, messages in locked.items():
            del self.errors[field]
            self.add_error(
                field,
                [
                    ValidationError(message, code=edit_rules.ORDER_FIELD_LOCKED)
                    for message in messages
                ],
            )
        return cleaned


class OfferedLines(forms.Form):
    """Refuses units posted for a line the dialog no longer offers (it was
    refunded or put back since the dialog opened): dropping them would
    carry out the rest of what staff asked for without it."""

    def clean(self):
        cleaned = super().clean()
        if self.is_bound and any(
            key.startswith(LINE_FIELD_PREFIX)
            and key not in self.fields
            and _positive(value)
            for key, value in self.data.items()
        ):
            raise forms.ValidationError(
                _(
                    "A line chosen is no longer offered as it was when the "
                    "dialog opened. Open the dialog again."
                ),
                code="line_no_longer_offered",
            )
        return cleaned


def _positive(value: object) -> bool:
    try:
        return int(str(value)) > 0
    except ValueError:
        return False


class StatementChoice(forms.Form):
    """The "For withdrawal statement" select of the refund and the restock
    dialogs: what staff pick to say which statement the units are for, so
    the statement's units are counted once (``order.withdrawals``).

    While the order has a statement the dialog can serve, the choice is
    required and explicit: a statement, or "Not for a withdrawal statement".
    A refund made for a statement but left unlinked would count beside it,
    and its statement could never be settled, so the dialog never assumes
    either answer. A form lists the statements with
    :meth:`_offer_statements`, which drops the select when there are none;
    a choice posted from a dialog opened before then is refused, never
    dropped."""

    withdrawal = forms.ChoiceField(
        label=_("For withdrawal statement"),
        widget=UnfoldAdminSelectWidget,
        help_text=_(
            "The order has a withdrawal statement this can be for. Choose "
            "it when these units are the ones it asked for, so they are not "
            "counted twice; otherwise choose that it is not for one."
        ),
    )

    #: The statements offered, by the select's value; none until offered.
    _statements: dict[str, OrderWithdrawal] = {}
    #: A statement was posted that the dialog no longer offers.
    _stale_statement = False

    def _offer_statements(self, statements: QuerySet[OrderWithdrawal]) -> None:
        self._statements = {str(s.pk): s for s in statements}
        self._stale_statement = False
        if self._statements:
            withdrawal = self.fields["withdrawal"]
            assert isinstance(withdrawal, forms.ChoiceField)
            withdrawal.choices = [
                ("", BLANK_CHOICE_LABEL),
                (NO_STATEMENT, _("Not for a withdrawal statement")),
                *((pk, str(s)) for pk, s in self._statements.items()),
            ]
        else:
            del self.fields["withdrawal"]
            posted = self.data.get("withdrawal") if self.is_bound else None
            self._stale_statement = posted not in (None, "", NO_STATEMENT)

    def clean(self):
        cleaned = super().clean()
        if self._stale_statement:
            raise forms.ValidationError(
                _(
                    "The withdrawal statement chosen can no longer take this. "
                    "Open the dialog again."
                ),
                code="withdrawal_no_longer_offered",
            )
        return cleaned

    def statement(self) -> OrderWithdrawal | None:
        """The statement chosen, or ``None`` for "not for a statement"."""
        choice = self.cleaned_data.get("withdrawal")
        return self._statements.get(choice) if choice else None


class ReturnOrderForm(OfferedLines, StatementChoice, BaseDialogForm):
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

    A refund can be made for one of the order's accepted withdrawal
    statements (``withdrawal``): its lines only, within the units the refunds
    made for it have left to pay, which ``refund_order`` checks again.
    """

    amount = TypedDecimalField(
        label=_("Goodwill amount"),
        max_digits=11,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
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
            StoredValues.stored_value_refundable(self.order)
            if self.order
            else Decimal(0)
        )
        self._offer_amount(provider, stored)
        self._offer_stalled()
        self._offer_retry()
        self._offer_statement()
        self._offer_lines(request)
        # Asked only where cash a courier collected can be paid back: there
        # is no provider to refund it, so staff say how they did.
        if not self._has_refundable_cash():
            del self.fields["repayment_reference"]

    def _offer_statement(self) -> None:
        """The order's accepted statements with units left to refund, and
        what each has left (``refund_lines.statement_refund_room``)."""
        self._rooms: dict[int, dict[int, int]] = {}
        if self.order is not None:
            for statement in OrderWithdrawal.objects.filter(
                order=self.order, status=OrderWithdrawalStatus.ACCEPTED
            ).order_by("pk"):
                room = statement_refund_room(self.order, statement)
                if any(room.values()):
                    self._rooms[statement.pk] = room
        self._offer_statements(
            OrderWithdrawal.objects.filter(pk__in=self._rooms).order_by("pk")
        )

    def _offered_units(self, item: OrderItem, left: int) -> int:
        """The most units of *item* the dialog offers, of the *left* the
        order has to refund; a line offered none is not shown."""
        return left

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
        is the amount offered (``RefundResume._attempts_to_resume``). The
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
        # Offered only where the locked path would resume it: an overdue
        # attempt and cash are never called again, so staff are pointed to
        # the reason instead.
        why = RefundResume.unresumable_reason(self.pending.shares)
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
        shipping when some of it is left."""
        self.items: list[OrderItem] = []
        order = self.order
        if order is None:
            del self.fields["include_shipping"]
            del self.fields["restock"]
            return
        try:
            gross = discounted_line_gross(order, None)
            units = paid_units(order)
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
            paid = units.get(item.pk, NO_UNITS)
            left = item.quantity - paid.total
            offered = self._offered_units(item, left)
            if offered <= 0:
                continue
            self.items.append(item)
            self.fields[self.field_name(item)] = TypedIntegerField(
                label=item.product_name or _("Unnamed Product"),
                min_value=0,
                max_value=offered,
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
                    "value": money(gross[item.pk] - paid.held),
                    "rate": item.vat_rate,
                },
            )
        shipping_left = Decimal(order.shipping_price.amount) - sum(
            held_shipping(order).values(), Decimal(0)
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
        return f"{LINE_FIELD_PREFIX}{item.pk}"

    def retrying(self) -> bool:
        return bool(
            self.pending is not None
            and not self.fields["retry_pending"].disabled
            and self.cleaned_data.get("retry_pending")
        )

    def retried(self) -> PendingRequest:
        """The pending refund a retry repeats."""
        assert self.pending is not None
        return self.pending

    def units(self) -> dict[int, int]:
        """Order line pk to the units staff ask to refund (zeros left out);
        the pending refund's own when it is retried."""
        if self.retrying():
            return dict(self.retried().request.units)
        return {
            item.pk: units
            for item in self.items
            if (units := self.cleaned_data.get(self.field_name(item)))
        }

    def shipping(self) -> bool:
        if self.retrying():
            return self.retried().request.include_shipping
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
            return self.retried().amount
        if self.order is not None and self.by_lines():
            return sum(
                (
                    piece.amount
                    for piece in plan_pieces(
                        self.order,
                        self.units(),
                        include_shipping=self.shipping(),
                        withdrawal=self.statement(),
                        allow_empty=True,
                    )
                ),
                Decimal(0),
            )
        return self.cleaned_data.get("amount")

    def _check_statement(self, statement: OrderWithdrawal) -> None:
        """What ``RefundService.refund_order`` refuses for a refund made for
        *statement*, said here first: a retry or no lines (a goodwill amount,
        the shipping alone), a line that is not on the statement, units past
        what the statement has left to refund, and a restock past what it
        has left to restock."""
        if self.retrying():
            raise forms.ValidationError(
                _(
                    "A retry repeats the refund it names, statement "
                    "included: give no withdrawal statement with it."
                )
            )
        units = self.units()
        if not units:
            raise forms.ValidationError(
                _(
                    "A refund for a withdrawal statement is made by its "
                    "lines: choose the units to refund."
                )
            )
        room = self._rooms[statement.pk]
        errors: dict[str, list[StrOrPromise]] = {}
        for item in self.items:
            asked = units.get(item.pk, 0)
            name = self.field_name(item)
            if asked and item.pk not in room:
                errors[name] = [
                    _("A line to refund is not on the withdrawal statement.")
                ]
            elif asked > room.get(item.pk, 0):
                errors[name] = [
                    _(
                        "The withdrawal statement has only %(left)s unit(s) "
                        "of a line left to refund, and %(units)s were asked."
                    )
                    % {"left": room[item.pk], "units": asked}
                ]
        if self.cleaned_data.get("restock"):
            on_statement = {
                line.order_item_id: line
                for line in OrderWithdrawalItem.objects.filter(
                    withdrawal=statement
                )
            }
            for item_pk, asked in units.items():
                line = on_statement.get(item_pk)
                if line is not None and asked > line.quantity - line.restocked:
                    errors["restock"] = [
                        _(
                            "The statement has only %(left)s unit(s) of this "
                            "line left to restock."
                        )
                        % {"left": line.quantity - line.restocked}
                    ]
        if errors:
            raise forms.ValidationError(errors)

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
        statement = self.statement()
        if statement is not None:
            self._check_statement(statement)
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
            and "repayment_reference" in self.fields
            and not cleaned.get("repayment_reference")
            and RefundClaim.asks_repayment_reference(
                self.order,
                Money(amount, self.order.amount_due.currency),
                by_lines=by_lines,
                retry_request_id=(
                    self.retried().request_id if self.retrying() else None
                ),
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
        attempt_field = self.fields["attempt"]
        assert isinstance(attempt_field, forms.ModelChoiceField)
        attempt_field.queryset = (
            RefundAttempt.objects.awaiting_staff()
            .filter(order_id=object_id)
            .order_by("created_at", "id")
        )
        attempt_field.label_from_instance = lambda obj: (
            f"{money(obj.amount.amount)} ({obj.created_at:%Y-%m-%d %H:%M})"
        )

    def clean(self):
        super().clean()
        cleaned = self.cleaned_data
        if cleaned.get("outcome") == self.OUTCOME_SETTLED and not cleaned.get(
            "reference"
        ):
            self.add_error(
                "reference",
                _("Enter the reference of the refund that was made."),
            )
        return cleaned


class ConfirmPaymentForm(BaseDialogForm):
    """The "Confirm payment received" dialog. It asks what the order's kind
    of payment needs: the bank's reference of a transfer, or the courier
    company and its payout's reference for cash it collected on delivery."""

    form_before_template = "admin/order/next_step.html"

    amount = TypedDecimalField(
        label=_("Amount received"),
        max_digits=11,
        decimal_places=2,
        min_value=Decimal("0.01"),
        help_text=_("Exactly what the order costs."),
    )
    courier = forms.CharField(
        label=_("Courier company"),
        max_length=100,
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "Who collected the cash. For your own driver, write their name."
        ),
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
        # Ids of its own, as in every dialog over the order's page.
        super().__init__(
            request, object_id, *args, auto_id="confirm_%s", **kwargs
        )
        self.order = get_object_or_404(
            Order.objects.select_related("pay_way"), pk=object_id
        )
        self.on_delivery = next_steps.cash_to_confirm(self.order)
        self.fields["amount"].initial = self.order.amount_due.amount
        if self.on_delivery:
            self._ask_about_the_payout()
        else:
            del self.fields["courier"]

    def _ask_about_the_payout(self) -> None:
        if parcel_number(self.order):
            recorded = self.order.shipping_carrier
            self.fields["courier"].initial = dict(linked_couriers()).get(
                recorded, recorded
            )
        reference = self.fields["reference"]
        reference.label = _("Payout reference")
        reference.help_text = _(
            "The number on the company's payout. One payout can cover many "
            "orders: write the same on each. Each parcel's cash pays one order. "
            "For your own driver, write the date or your receipt's number."
        )

    def get_before_template_context(
        self, request, object_id=None
    ) -> dict[str, Any]:
        if not self.on_delivery:
            return {
                "effects": [
                    _(
                        "Records the transfer on the order's payment ledger "
                        "and marks the order paid. Who confirmed it, when and "
                        "how much is kept on the order."
                    )
                ]
            }
        names = dict(linked_couriers())
        return {
            "warnings": [
                _(
                    "%(carrier)s also has parcel %(number)s of this order, "
                    "paid on delivery. If it reports cash too, the order "
                    "shows as paid twice, and you refund one of the two."
                )
                % {
                    "carrier": names.get(live.carrier, live.carrier),
                    "number": live.voucher.number,
                }
                for live in cash_to_come(self.order).of_replaced_parcels
            ],
            "effects": self._effects_of_the_cash(),
        }

    def _effects_of_the_cash(self) -> list[StrOrPromise]:
        if self.order.status == OrderStatus.COMPLETED:
            return [
                _(
                    "Records the cash on the order's payment ledger and marks "
                    "the order paid. Who confirmed it, when and how much is "
                    "kept on the order. The customer is not told."
                )
            ]
        return [
            _(
                "Records the cash on the order's payment ledger, marks the "
                "order paid and completes it. Who confirmed it, when and how "
                "much is kept on the order. The customer is not told."
            ),
            *next_steps.points_given(self.order),
        ]


class RestockReturnedForm(OfferedLines, StatementChoice, BaseDialogForm):
    """The "Restock returned items" dialog of an order.

    One quantity per line that still has units not put back, capped at
    what is left (``OrderItem.refunded_quantity`` counts what was). The
    caps only guide the staff member: ``OrderItem.refund`` checks them
    again under the line's lock, so a stale dialog cannot restock twice.

    A restock can be made for one of the order's withdrawal statements that
    is not rejected (``withdrawal``): the goods usually come back before the
    refund, and a return with no refund yet is the statement's own.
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
        self._offer_statements(
            OrderWithdrawal.objects.filter(
                order_id=object_id,
                pk__in=OrderWithdrawalItem.objects.filter(
                    restocked__lt=F("quantity")
                ).values("withdrawal"),
            )
            .exclude(status=OrderWithdrawalStatus.REJECTED)
            .order_by("pk")
        )
        for item in self.items:
            self.fields[self.field_name(item)] = TypedIntegerField(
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
        return f"{LINE_FIELD_PREFIX}{item.pk}"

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
        statement = self.statement()
        if statement is not None:
            self._check_statement(statement)
        return cleaned

    def _check_statement(self, statement: OrderWithdrawal) -> None:
        """What ``WithdrawalService.record_restock`` refuses, said here
        first: a line that is not on the statement, and units past what the
        statement has left to restock."""
        on_statement = {
            line.order_item_id: line
            for line in OrderWithdrawalItem.objects.filter(withdrawal=statement)
        }
        errors: dict[str, list[StrOrPromise]] = {}
        for item in self.items:
            asked = self.quantities().get(item.pk, 0)
            line = on_statement.get(item.pk)
            if not asked:
                continue
            if line is None:
                errors[self.field_name(item)] = [
                    _("A line chosen is not on the withdrawal statement.")
                ]
            elif asked > line.quantity - line.restocked:
                errors[self.field_name(item)] = [
                    _(
                        "The statement has only %(left)s unit(s) of this "
                        "line left to restock."
                    )
                    % {"left": line.quantity - line.restocked}
                ]
        if errors:
            raise forms.ValidationError(errors)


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
