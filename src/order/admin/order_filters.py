"""The order list filters."""

from datetime import timedelta

from django.db.models import Max
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import DropdownFilter

from admin.filters import (
    ACQUISITION_SOURCE_MAX_CHOICES,
    AcquisitionSourceFilter,
)
from order.accounting import receipt_rules
from order.accounting.credit_allocation import blockers as credit_blockers
from order.accounting.return_documents import orders_owing_return_receipt
from order.checkout.attribution import NEWSLETTER_MEDIUM, NEWSLETTER_SOURCE
from order.enum.status import OrderStatus
from order.models.attribution import OrderAttribution
from order.payments.cash_not_received import orders_without_their_cash
from order.payments.payment_hold import payment_review_orders


class OrderSourceFilter(AcquisitionSourceFilter):
    """The sources orders were attributed to at checkout."""

    model = OrderAttribution


class OrderCartSourceFilter(AcquisitionSourceFilter):
    """The sources orders' carts were started from: the order list's
    conversion by cart source."""

    title = _("Cart source")
    parameter_name = "cart_source"
    model = OrderAttribution
    source_field = "cart_source"
    type_field = "cart_source_type"
    lookup = "attribution__cart_source"


class NewsletterCampaignFilter(DropdownFilter):
    """Orders whose visit came from a newsletter campaign's links, by the
    tag they were recorded with: the campaign's id and name."""

    title = _("Newsletter campaign")
    parameter_name = "newsletter_campaign"

    def lookups(self, request, model_admin):
        tags = (
            OrderAttribution.objects.filter(
                source=NEWSLETTER_SOURCE,
                medium=NEWSLETTER_MEDIUM,
                campaign__regex=r"^[0-9]+-",
            )
            .values("campaign")
            .annotate(latest=Max("order_id"))
            .order_by("-latest")
            .values_list("campaign", flat=True)[:ACQUISITION_SOURCE_MAX_CHOICES]
        )
        return [(tag.partition("-")[0], tag) for tag in tags]

    def queryset(self, request, queryset):
        campaign_id = self.value()
        if campaign_id and campaign_id.isdecimal():
            return queryset.from_campaign(int(campaign_id))
        return queryset


class WholesaleOrderFilter(DropdownFilter):
    """Orders priced with a B2B customer group (the order-create paths
    stamp ``metadata["b2b_pricing"]`` whenever group pricing applied)."""

    title = _("Wholesale")
    parameter_name = "wholesale"

    def lookups(self, request, model_admin):
        return [
            ("yes", _("Wholesale-priced")),
            ("no", _("Retail-priced")),
        ]

    def queryset(self, request, queryset):
        match self.value():
            case "yes":
                return queryset.filter(metadata__has_key="b2b_pricing")
            case "no":
                return queryset.exclude(metadata__has_key="b2b_pricing")
            case _:
                return queryset


class PaymentReviewFilter(DropdownFilter):
    """Orders a provider charged for an amount that did not match, still
    PENDING and with the charge not accepted: nothing but a person decides
    them (``payment_hold.payment_review_orders``, the rule behind the
    dashboard counter)."""

    title = _("Payment review")
    parameter_name = "payment_review"

    def lookups(self, request, model_admin):
        return [("yes", _("Charge waiting for a decision"))]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(pk__in=payment_review_orders().values("pk"))
        return queryset


class RefundOwedFilter(DropdownFilter):
    """Closed orders that still hold the customer's money
    (``OrderQuerySet.refund_owed``).

    A cancel refunds a paid order through its provider, and a refund the
    provider refuses leaves the order cancelled with its payment still
    COMPLETED (``RefundService.refund_order`` records why in the order's
    history); a cancelled order refunded only in part still owes the
    rest, and one that closed unpaid owes what came later. This is the
    worklist for refunding those by hand.
    """

    title = _("Refund")
    parameter_name = "refund_owed"

    def lookups(self, request, model_admin):
        return [("yes", _("Closed but still paid"))]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.refund_owed()
        return queryset


class CashNotReceivedFilter(DropdownFilter):
    """Orders whose cash on delivery is overdue, whoever the courier is
    (``cash_not_received.orders_without_their_cash``, the rule behind the
    dashboard counter)."""

    title = _("Cash on delivery")
    parameter_name = "cash_on_delivery"

    def lookups(self, request, model_admin):
        return [("not_received", _("Delivered, cash not received"))]

    def queryset(self, request, queryset):
        if self.value() == "not_received":
            return queryset.filter(
                pk__in=orders_without_their_cash().values("pk")
            )
        return queryset


class ReturnReceiptOwedFilter(DropdownFilter):
    """Orders whose parcel came back undelivered and whose return receipt
    (myDATA 10.2) was never created
    (``return_documents.orders_owing_return_receipt``, the rule behind the
    dashboard counter)."""

    title = _("Return receipt")
    parameter_name = "return_receipt"

    def lookups(self, request, model_admin):
        return [("owed", _("Owed to myDATA"))]

    def queryset(self, request, queryset):
        if self.value() == "owed":
            return queryset.filter(
                pk__in=orders_owing_return_receipt().values("pk")
            )
        return queryset


class OverchargedFilter(DropdownFilter):
    """Orders the customer paid more than the order is for, until refunds
    bring the ledger back (``OrderQuerySet.overcharged``, the rule behind
    the dashboard counter)."""

    title = _("Overcharge")
    parameter_name = "overcharged"

    def lookups(self, request, model_admin):
        return [("yes", _("Paid more than the order is for"))]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.overcharged()
        return queryset


class BooksFilter(DropdownFilter):
    """Orders whose refund books need a person: a receipt waiting for a
    refund to be settled (``metadata["receipt_deferred"]``), refunded
    money past what the receipt could credit
    (``CreditAllocation.uncovered``), or a sale put back whose new receipt
    nobody issued (``receipt_rules.put_back_without_receipt``). The store
    dashboard links here."""

    title = _("Refund books")
    parameter_name = "books"

    def lookups(self, request, model_admin):
        return [
            ("receipt_waiting", _("Receipt waiting for a refund")),
            ("beyond_receipt", _("Beyond or short of the receipt")),
            ("put_back", _("Sale put back, no receipt yet")),
        ]

    def queryset(self, request, queryset):
        if self.value() == "receipt_waiting":
            return queryset.receipt_deferred()
        if self.value() == "beyond_receipt":
            return queryset.filter(
                pk__in=credit_blockers.uncovered_orders().values("order_id")
            )
        if self.value() == "put_back":
            return queryset.filter(
                pk__in=receipt_rules.put_back_without_receipt().values("pk")
            )
        return queryset


class ChargebackDecisionFilter(DropdownFilter):
    """Orders that lost a dispute and still wait for staff to say whether
    the goods came back (``OrderQuerySet.awaiting_chargeback_decision``,
    the rule behind the dashboard counter)."""

    title = _("Chargeback")
    parameter_name = "chargeback"

    def lookups(self, request, model_admin):
        return [("undecided", _("Goods not yet settled"))]

    def queryset(self, request, queryset):
        if self.value() == "undecided":
            return queryset.awaiting_chargeback_decision()
        return queryset


class FollowUpFilter(DropdownFilter):
    """Orders that need follow-up (``order.lifecycle.follow_up``: waited the
    store's ``ORDER_FOLLOW_UP_DAYS``, or open behind a canceled parcel);
    the rule is ``OrderQuerySet.needing_follow_up``, the same one behind
    the badge and the dashboard counter."""

    title = _("Needs follow-up")
    parameter_name = "follow_up"

    def lookups(self, request, model_admin):
        return [("yes", _("Yes")), ("no", _("No"))]

    def queryset(self, request, queryset):
        match self.value():
            case "yes":
                return queryset.needing_follow_up()
            case "no":
                return queryset.filter(needs_follow_up=False)
            case _:
                return queryset


class RecentOrdersFilter(DropdownFilter):
    title = _("Recent Orders")
    parameter_name = "recent_orders"

    def lookups(self, request, model_admin):
        return [
            ("today", _("Today")),
            ("week", _("This Week")),
            ("month", _("This Month")),
            ("urgent", _("Urgent (24h+ Pending)")),
        ]

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == "today":
            return queryset.filter(created_at__date=now.date())
        elif self.value() == "week":
            return queryset.filter(created_at__gte=now - timedelta(days=7))
        elif self.value() == "month":
            return queryset.filter(created_at__gte=now - timedelta(days=30))
        elif self.value() == "urgent":
            return queryset.filter(
                status=OrderStatus.PENDING,
                created_at__lt=now - timedelta(hours=24),
            )
        return queryset
