import logging
from collections.abc import Callable
from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Prefetch, QuerySet, Sum
from django.http import Http404, HttpRequest, HttpResponse
from django.urls import reverse
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.datasets import BaseDataset
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.forms import BaseDialogForm
from unfold.sections import TableSection
from unfold.widgets import (
    UnfoldAdminRadioSelectWidget,
    UnfoldAdminSelectWidget,
    UnfoldAdminTextInputWidget,
)

from admin.base import BaseModelAdmin
from admin.datasets import RelatedDatasetAdmin
from admin.displays import change_link, choice_label, money
from admin.export import ExportActionMixin
from admin.responses import hx_redirect
from core.forms.numbers import NumberInput, TypedDecimalField
from giftcard import delivery, disputes, staff_limits, tasks
from giftcard.enum import (
    GiftCardDisputeStatus,
    GiftCardStatus,
    GiftCardTransactionKind,
    GiftCardWithdrawalStatus,
)
from giftcard.models import (
    GiftCard,
    GiftCardDispute,
    GiftCardPurchase,
    GiftCardTransaction,
    GiftCardWithdrawal,
)
from giftcard.services import GiftCardError, GiftCardService
from giftcard.withdrawals import (
    GiftCardWithdrawalService,
    GiftCardWithdrawalStatusError,
)
from order.enum.dispute import DisputeReading
from tenant.celery import dispatch_on_commit

logger = logging.getLogger(__name__)


def _over_limit_message():
    return _(
        "This is above the limit a staff member can put on gift cards in "
        "one step. The store's owner can do it."
    )


def _over_daily_limit_message():
    return _(
        "This takes you above the limit a staff member can put on gift "
        "cards in a day. The store's owner can do it."
    )


def _refuse_over_limit(request, amount) -> None:
    logger.warning(
        "Gift-card value above the staff limit refused",
        extra={"user_id": request.user.pk, "amount": str(amount)},
    )


def _check_issue_limit(request, amount: Decimal) -> None:
    """Refuse *amount* above the per-step or the daily limit. The daily
    total is read under the staff member's lock, which the surrounding
    transaction (the admin's changeform, or the adjustment) holds until the
    row is written."""
    if staff_limits.over_staff_limit(request.user, amount):
        _refuse_over_limit(request, amount)
        raise forms.ValidationError(_over_limit_message())
    if staff_limits.over_daily_limit(request.user, amount):
        _refuse_over_limit(request, amount)
        raise forms.ValidationError(_over_daily_limit_message())


def _above_limit_note(user, amount: Decimal) -> str:
    """A ledger note when the owner (or a superuser) put on more than the
    staff limit, per step or for the day: who did it is on the row
    (``created_by``) and in the admin log. Read under the lock
    :func:`_check_issue_limit` took, before the row is written."""
    note = ""
    limit = staff_limits.issue_limit()
    if limit > 0 and amount > limit:
        note += f" [above the staff limit of {limit}, authorised by the owner]"
    daily = staff_limits.daily_limit()
    if staff_limits.exceeds_daily_limit(user, amount):
        note += (
            f" [above the staff daily limit of {daily}, authorised by "
            "the owner]"
        )
    return note


def _issue_description(user, amount) -> str:
    return str(_("Issued via admin")) + _above_limit_note(
        user, Decimal(str(amount))
    )


class GiftCardAdminForm(forms.ModelForm):
    def clean(self):
        cleaned = super().clean()
        # A save that moves neither date is not refused for them.
        if self.instance.delivered_at is None and (
            {"deliver_at", "expires_at"} & set(self.changed_data)
        ):
            expires_at = self.cleaned_data.get("expires_at")
            if self.instance._state.adding and expires_at is None:
                # What ``GiftCardService.issue`` gives a card without one.
                expires_at = GiftCardService.default_expiry()
            try:
                GiftCardService.validate_delivery_date(
                    self.cleaned_data.get("deliver_at"), expires_at
                )
            except GiftCardError as error:
                self.add_error("deliver_at", error)
        return cleaned


class AdjustBalanceForm(BaseDialogForm):
    amount = TypedDecimalField(
        label=_("Adjustment amount"),
        max_digits=11,
        decimal_places=2,
        # An amount to take off is typed with a minus.
        widget=NumberInput(attrs={"inputmode": "text"}),
        help_text=_(
            "Positive adds balance, negative removes it (never below "
            "the current balance)"
        ),
    )
    reason = forms.CharField(
        label=_("Reason"),
        max_length=255,
        widget=UnfoldAdminTextInputWidget,
        help_text=_("Recorded on the ledger row"),
    )


class TransactionsTableSection(TableSection):
    verbose_name = _("Ledger")
    height = 300
    related_name = "transactions"
    fields = ["pk", "kind", "amount", "order", "created_at"]


class LedgerDatasetAdmin(RelatedDatasetAdmin):
    parent_field = "gift_card"
    list_display = ("kind", "amount", "order", "created_by", "created_at")
    staff_actor_fields = ("created_by",)
    ordering = ("-created_at",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("order")


class LedgerDataset(BaseDataset):
    model = GiftCardTransaction
    model_admin = LedgerDatasetAdmin
    title = _("Ledger")
    tab = True


def _blocked_by_withdrawal(card: GiftCard) -> bool:
    return (
        card.purchase_id is not None
        and GiftCardWithdrawal.objects.filter(purchase_id=card.purchase_id)
        .exclude(status=GiftCardWithdrawalStatus.REJECTED)
        .exists()
    )


@admin.register(GiftCard)
class GiftCardAdmin(BaseModelAdmin):
    form = GiftCardAdminForm
    list_display = (
        "code",
        "balance_display",
        "initial_value",
        "status_label",
        "source",
        "recipient_email",
        "expires_at",
        "delivered_at",
    )
    list_filter = (
        "status",
        "source",
        ("expires_at", RangeDateTimeFilter),
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("code", "recipient_email", "issued_to__email")
    autocomplete_fields = ("issued_to",)
    list_select_related = ("issued_to", "purchase")
    list_sections = [TransactionsTableSection]
    change_form_datasets = [LedgerDataset]
    readonly_fields = (
        "uuid",
        "code",
        "source",
        "purchase",
        "hold",
        "delivered_at",
        "delivery_refusals",
        "delivery_failures",
        "created_at",
        "updated_at",
    )
    actions_detail = ["adjust_balance", "disable_card", "resend_delivery"]
    ordering = ("-created_at",)
    list_per_page = 50

    fieldsets = (
        (
            _("Card"),
            {
                "classes": ("tab",),
                "fields": (
                    "code",
                    "initial_value",
                    "status",
                    "hold",
                    "expires_at",
                    "source",
                    "purchase",
                    "issued_to",
                ),
            },
        ),
        (
            _("Delivery"),
            {
                "classes": ("tab",),
                "fields": (
                    "recipient_email",
                    "recipient_name",
                    "sender_name",
                    "message",
                    "deliver_at",
                    "delivered_at",
                    "delivery_refusals",
                    "delivery_failures",
                ),
            },
        ),
    )

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        # A card a withdrawal blocks stays blocked until the statement is
        # rejected (``giftcard.withdrawals``).
        if obj is not None and _blocked_by_withdrawal(obj):
            return (*fields, "status")
        return fields

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        if obj is None:
            # ``get_form`` builds a fresh form class per call, so the
            # validator that closes over this request is this request's.
            form.base_fields["initial_value"].validators.append(
                lambda value: _check_issue_limit(
                    request, Decimal(str(value.amount))
                )
            )
        return form

    def save_model(self, request, obj, form, change):
        if change:
            if "recipient_email" in form.changed_data:
                delivery.forget(obj)
            super().save_model(request, obj, form, change)
            return
        # Admin-issued card: route through the service so the code and
        # the ISSUE ledger row are minted consistently.
        card = GiftCardService.issue(
            obj.initial_value,
            issued_to=obj.issued_to,
            recipient_email=obj.recipient_email,
            recipient_name=obj.recipient_name,
            sender_name=obj.sender_name,
            message=obj.message,
            deliver_at=obj.deliver_at,
            expires_at=obj.expires_at,
            created_by=request.user,
            description=_issue_description(
                request.user, obj.initial_value.amount
            ),
        )
        obj.pk = card.pk
        obj.uuid = card.uuid
        obj.code = card.code

    def get_queryset(self, request):
        """The ledger sum (``GiftCard.balance``) and the ledger section's
        rows, fetched with the page rather than once per card."""
        return (
            super()
            .get_queryset(request)
            .annotate(ledger_total=Sum("transactions__amount"))
            .prefetch_related(
                Prefetch(
                    "transactions",
                    queryset=GiftCardTransaction.objects.select_related(
                        "order"
                    ),
                )
            )
        )

    @display(
        description=_("Balance"), formatting="price", ordering="ledger_total"
    )
    def balance_display(self, obj):
        return money(obj.balance.amount)

    @display(
        description=_("Status"),
        label={
            GiftCardStatus.ACTIVE: "success",
            GiftCardStatus.DISABLED: "danger",
            GiftCardDisputeStatus.OPEN: "warning",
        },
    )
    def status_label(self, obj):
        if obj.status == GiftCardStatus.ACTIVE and obj.is_expired:
            return GiftCardStatus.DISABLED, _("Expired")
        if obj.status == GiftCardStatus.ACTIVE and obj.is_on_hold:
            return GiftCardDisputeStatus.OPEN, _("On hold")
        return obj.status, obj.get_status_display()

    @display(description=_("On hold"))
    def hold(self, obj):
        if not obj.is_on_hold:
            return None
        return _(
            "The payment that bought this card is in dispute, so the card "
            "cannot be used to pay. If you win the dispute it works again; "
            "if you lose it, the card is voided."
        )

    @action(
        description=_("Adjust balance"),
        permissions=["change"],
        icon="tune",
        dialog=ActionDialog(
            title=_("Adjust gift card balance"),
            description=_(
                "Writes an ADJUST row on the ledger — the card "
                "history stays auditable."
            ),
            form_class=AdjustBalanceForm,
        ),
    )
    def adjust_balance(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        amount = form.cleaned_data["amount"]
        # One transaction from the daily total read to the row written,
        # under the staff member's lock, so two adjustments cannot both
        # pass on the same total.
        with transaction.atomic():
            # The card's lock, which a withdrawal statement takes: one
            # sent meanwhile is seen here.
            card = GiftCard.objects.select_for_update().get(pk=object_id)
            if _blocked_by_withdrawal(card):
                self.message_user(
                    request,
                    _(
                        "A withdrawal statement stands for this card's "
                        "purchase, so its balance cannot be adjusted."
                    ),
                    messages.ERROR,
                )
            elif amount > 0 and staff_limits.over_staff_limit(
                request.user, amount
            ):
                _refuse_over_limit(request, amount)
                self.message_user(
                    request, _over_limit_message(), messages.ERROR
                )
            elif amount > 0 and staff_limits.over_daily_limit(
                request.user, amount
            ):
                _refuse_over_limit(request, amount)
                self.message_user(
                    request, _over_daily_limit_message(), messages.ERROR
                )
            elif amount < 0 and -amount > Decimal(str(card.balance.amount)):
                self.message_user(
                    request,
                    _("Cannot remove more than the current balance."),
                    messages.ERROR,
                )
            else:
                note = (
                    _above_limit_note(request.user, amount)
                    if amount > 0
                    else ""
                )
                GiftCardTransaction.objects.create(
                    gift_card=card,
                    kind=GiftCardTransactionKind.ADJUST,
                    amount=amount,
                    created_by=request.user,
                    # The note is what records the authorisation, so it is
                    # the reason that gives way when the two do not fit.
                    description=form.cleaned_data["reason"][: 255 - len(note)]
                    + note,
                )
                if note:
                    self.log_change(
                        request, card, f"Added {amount} above the staff limit"
                    )
                self.message_user(
                    request, _("Balance adjusted."), messages.SUCCESS
                )
        return HttpResponse(
            headers={
                "HX-Redirect": reverse(
                    "admin:giftcard_giftcard_change", args=[object_id]
                ),
            }
        )

    @action(
        description=_("Disable card"),
        icon="block",
        permissions=["change"],
        dialog=ActionDialog(
            title=_("Disable the card"),
            description=_(
                "The card can no longer be used to pay. Its balance is kept."
            ),
        ),
    )
    def disable_card(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        GiftCard.objects.filter(pk=object_id).update(
            status=GiftCardStatus.DISABLED
        )
        self.message_user(request, _("Card disabled."), messages.SUCCESS)

        return hx_redirect(
            reverse("admin:giftcard_giftcard_change", args=[object_id])
        )

    @action(
        description=_("Resend delivery email"),
        icon="forward_to_inbox",
        permissions=["change"],
        dialog=ActionDialog(
            title=_("Resend the delivery email"),
            description=_(
                "Sends the gift card's delivery email to its recipient again."
            ),
        ),
    )
    def resend_delivery(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        card = GiftCard.objects.mailable().filter(pk=object_id).first()
        if card is not None:
            delivery.start_again(card)
            dispatch_on_commit(tasks.deliver_gift_card_email, [object_id])
            self.message_user(
                request, _("Delivery email queued."), messages.SUCCESS
            )
        else:
            self.message_user(
                request,
                _(
                    "The card was not sent: it is blocked, expired or empty, "
                    "it has no recipient email, or its payment is in dispute."
                ),
                messages.ERROR,
            )

        return hx_redirect(
            reverse("admin:giftcard_giftcard_change", args=[object_id])
        )


@admin.register(GiftCardTransaction)
class GiftCardTransactionAdmin(ExportActionMixin, BaseModelAdmin):
    actions = ["export_csv", "export_xml"]

    list_display = (
        "gift_card",
        "kind",
        "amount",
        "order",
        "created_by",
        "created_at",
    )
    list_filter = (
        "kind",
        # Autocomplete, not a dropdown of every card ever issued.
        ("gift_card", AutocompleteSelectFilter),
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("gift_card__code", "description")
    list_select_related = ("gift_card", "order")
    staff_actor_fields = ("created_by",)
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    list_per_page = 50

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class DisputeChoiceField(forms.ModelChoiceField):
    """An open dispute, with what its provider says of it."""

    def __init__(
        self,
        queryset: QuerySet[GiftCardDispute],
        readings: dict[int, DisputeReading],
    ):
        self.readings = readings
        super().__init__(
            queryset,
            label=_("Dispute"),
            empty_label=None,
            widget=UnfoldAdminSelectWidget,
        )

    def label_from_instance(self, obj):
        return gettext("%(dispute)s, your payment provider says: %(state)s") % {
            "dispute": obj.dispute_id,
            "state": self.readings[obj.pk].label,
        }


class CloseDisputeForm(BaseDialogForm):
    """How an open dispute ended, for a provider's report that never came. It
    asks the provider first and shows what it says."""

    dispute = DisputeChoiceField(GiftCardDispute.objects.none(), {})
    outcome = forms.ChoiceField(
        label=_("How it ended"),
        choices=[
            (
                GiftCardDisputeStatus.WON,
                _("In the store's favour: the card can be used again"),
            ),
            (
                GiftCardDisputeStatus.LOST,
                _("Against the store: the card is voided for good"),
            ),
        ],
        widget=UnfoldAdminRadioSelectWidget,
    )
    reason = forms.CharField(
        label=_("Reason"),
        max_length=255,
        widget=UnfoldAdminTextInputWidget,
        help_text=_("Kept with the dispute, for your team."),
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        still_open = GiftCardDispute.objects.filter(
            purchase_id=object_id, status=GiftCardDisputeStatus.OPEN
        ).select_related("purchase")
        # Asked once for each request: the dialog shows it, and the save
        # judges by it.
        self.readings = {
            dispute.pk: disputes.read_from_provider(dispute)
            for dispute in still_open
        }
        self.fields["dispute"] = DisputeChoiceField(still_open, self.readings)


class DisputeDatasetAdmin(RelatedDatasetAdmin):
    parent_field = "purchase"
    list_display = (
        "dispute_id",
        "status",
        "opened_at",
        "closed_at",
        "closed_by",
        "close_reason",
        "provider_said",
    )
    staff_actor_fields = ("closed_by",)


class DisputeDataset(BaseDataset):
    model = GiftCardDispute
    model_admin = DisputeDatasetAdmin
    title = _("Payment disputes")
    tab = True


@admin.register(GiftCardPurchase)
class GiftCardPurchaseAdmin(BaseModelAdmin):
    list_display = (
        "uuid",
        "amount",
        "buyer_email",
        "recipient_email",
        "status",
        "payment_dispute",
        "created_at",
    )
    readonly_fields = ("payment_dispute", "disputed_at", "used_value")
    change_form_datasets = [DisputeDataset]
    actions_detail = ["close_dispute"]
    date_hierarchy = "created_at"
    list_filter = (
        "status",
        "dispute_status",
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("uuid", "buyer_email", "recipient_email", "payment_id")
    ordering = ("-created_at",)
    list_per_page = 50

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @display(description=_("Payment dispute"))
    def payment_dispute(self, obj):
        return obj.get_dispute_status_display() or None

    @display(description=_("Used on orders"), formatting="price")
    def used_value(self, obj):
        """What a dispute lost would cost the store."""
        return money(GiftCardWithdrawalService.facts(obj).used)

    def has_close_dispute_permission(self, request, object_id=None):
        """Whoever may refund an order, while a dispute stands open. Nothing
        else of a purchase is edited here."""
        return (
            object_id is not None
            and request.user.has_perm("order.change_order")
            and GiftCardDispute.objects.filter(
                purchase_id=object_id, status=GiftCardDisputeStatus.OPEN
            ).exists()
        )

    @action(
        description=_("Close the dispute"),
        permissions=["close_dispute"],
        icon="gavel",
        dialog=ActionDialog(
            title=_("Close the dispute"),
            description=_(
                "Only when the dispute has ended and this page still shows it "
                "open: normally your payment provider's report closes it by "
                "itself. Check its dashboard first. If the dispute is not "
                "over and you release the card, what is spent from it can be "
                "lost."
            ),
            form_class=CloseDisputeForm,
        ),
    )
    def close_dispute(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        dispute = form.cleaned_data["dispute"]
        outcome = GiftCardDisputeStatus(form.cleaned_data["outcome"])
        said = form.readings[dispute.pk]
        try:
            with transaction.atomic():
                disputes.close_by_staff(
                    dispute,
                    outcome=outcome,
                    reason=form.cleaned_data["reason"],
                    provider_said=said,
                    user=request.user,
                )
                # Not the reason: it can name the buyer, and this log is not
                # erased with them.
                note = (
                    f"Closed payment dispute {dispute.dispute_id} as "
                    f"{outcome}; the provider said: {said}"
                )
                purchase = dispute.purchase
                self.log_change(request, purchase, note)
                for card in purchase.gift_cards.all():
                    self.log_change(request, card, note)
        except disputes.GiftCardDisputeError as error:
            messages.error(request, str(error.message))
        else:
            messages.success(request, _("The dispute is closed."))
        return hx_redirect(
            reverse("admin:giftcard_giftcardpurchase_change", args=[object_id])
        )


class RejectGiftCardWithdrawalForm(BaseDialogForm):
    note = forms.CharField(
        label=_("Why it is rejected"),
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "Kept on the statement for your team. The buyer is not emailed: "
            "tell them yourself."
        ),
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        # An erased statement takes no note, so none can be asked for.
        if GiftCardWithdrawal.objects.filter(
            pk=object_id, personal_data_erased_at__isnull=False
        ).exists():
            del self.fields["note"]


@admin.register(GiftCardWithdrawal)
class GiftCardWithdrawalAdmin(BaseModelAdmin):
    """The store's gift card withdrawal statements. A statement is what the
    buyer sent, so nothing of it is edited; the rules are
    ``GiftCardWithdrawalService``'s."""

    list_display = (
        "id",
        "purchase_link",
        "full_name",
        "status_label",
        "submitted_at",
    )
    list_filter = (
        "status",
        ("submitted_at", RangeDateTimeFilter),
    )
    search_fields = ("=purchase__id", "full_name", "email")
    ordering = ("-submitted_at", "-id")
    list_select_related = ("purchase",)
    readonly_fields = (
        "purchase_link",
        "full_name",
        "email",
        "reason",
        "submitted_at",
        "price",
        "used_value",
        "removed_by_staff",
        "provider_refunded",
        "paid_by_staff",
        "to_refund",
        "payment_dispute",
        "status",
        "refunded_by",
        "staff_note",
    )
    fieldsets = (
        (
            None,
            {
                "fields": readonly_fields,
                "description": _(
                    "If the recipient paid for an order with this card and "
                    "returns it, the value goes back on the blocked card and "
                    "is added to what you refund the buyer."
                ),
            },
        ),
    )
    actions_detail = ["reject_withdrawal", "mark_withdrawal_refunded"]

    status_label = choice_label(
        "status",
        variants={
            GiftCardWithdrawalStatus.SUBMITTED: "warning",
            GiftCardWithdrawalStatus.REFUNDED: "success",
            GiftCardWithdrawalStatus.REJECTED: "danger",
        },
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        # The record that the buyer withdrew, and when.
        return False

    @display(description=_("Purchase"))
    def purchase_link(self, obj):
        return change_link(
            self.admin_site,
            GiftCardPurchase,
            obj.purchase_id,
            f"#{obj.purchase_id}",
        )

    @display(description=_("Price"), formatting="price")
    def price(self, obj):
        return money(obj.purchase.amount.amount)

    @display(description=_("Used on orders"), formatting="price")
    def used_value(self, obj):
        facts = GiftCardWithdrawalService.facts(obj.purchase)
        return money(facts.used)

    @display(description=_("Removed by staff"), formatting="price")
    def removed_by_staff(self, obj):
        return money(GiftCardWithdrawalService.facts(obj.purchase).removed)

    @display(description=_("Refunded by the provider"), formatting="price")
    def provider_refunded(self, obj):
        return money(obj.purchase.refunded_amount)

    @display(description=_("Paid by staff"), formatting="price")
    def paid_by_staff(self, obj):
        return money(obj.purchase.refunded_by_staff)

    @display(description=_("Still to refund"), formatting="price")
    def to_refund(self, obj):
        owed = (
            GiftCardWithdrawalService.owed(obj.purchase)
            if obj.status == GiftCardWithdrawalStatus.SUBMITTED
            else 0
        )
        return money(owed)

    @display(description=_("Payment dispute"))
    def payment_dispute(self, obj):
        return obj.purchase.get_dispute_status_display() or None

    @action(
        description=_("Reject"),
        permissions=["change"],
        variant=ActionVariant.DANGER,
        icon="cancel",
        dialog=ActionDialog(
            title=_("Reject the withdrawal"),
            description=_(
                "For a statement that does not count. The card can be used "
                "again."
            ),
            form_class=RejectGiftCardWithdrawalForm,
        ),
    )
    def reject_withdrawal(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        def reject(withdrawal: GiftCardWithdrawal) -> StrOrPromise:
            GiftCardWithdrawalService.reject(
                withdrawal, form.cleaned_data.get("note", "")
            )
            return _("Withdrawal rejected.")

        return self._move(request, object_id, reject)

    @action(
        description=_("Mark as refunded"),
        permissions=["change"],
        icon="task_alt",
        dialog=ActionDialog(
            title=_("Mark as refunded"),
            description=_(
                "For money paid back outside your payment provider. Pays "
                "nothing, and empties the card. Do not use it for a refund "
                "made in your provider's dashboard: that one closes the "
                "statement by itself, and recording it here counts it twice. "
                "While the payment is disputed, do not pay the buyer: their "
                "bank may return the same money."
            ),
        ),
    )
    def mark_withdrawal_refunded(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        def mark_refunded(withdrawal: GiftCardWithdrawal) -> StrOrPromise:
            GiftCardWithdrawalService.mark_refunded(withdrawal)
            return _("Withdrawal marked as refunded.")

        return self._move(request, object_id, mark_refunded)

    def _move(
        self,
        request: HttpRequest,
        object_id: str | None,
        move: Callable[[GiftCardWithdrawal], StrOrPromise],
    ) -> HttpResponse:
        withdrawal = self.get_object(request, object_id) if object_id else None
        if withdrawal is None:
            raise Http404
        try:
            done = move(withdrawal)
        except GiftCardWithdrawalStatusError as error:
            messages.error(request, str(error.message))
        else:
            self.log_change(request, withdrawal, str(done))
            messages.success(request, done)
        return hx_redirect(
            reverse(
                f"{self.admin_site.name}:giftcard_giftcardwithdrawal_change",
                args=[withdrawal.pk],
            )
        )
