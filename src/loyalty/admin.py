from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    ChoicesDropdownFilter,
    RangeDateTimeFilter,
)
from unfold.decorators import display

from admin.base import BaseModelAdmin, BaseTranslatableAdmin
from admin.displays import header_two_line
from admin.export import ExportActionMixin
from loyalty.models.referral import Referral
from loyalty.models.tier import LoyaltyTier
from loyalty.models.transaction import PointsTransaction


@admin.register(LoyaltyTier)
class LoyaltyTierAdmin(BaseTranslatableAdmin):
    ordering_field = "sort_order"
    hide_ordering_field = True

    list_display = (
        "name_display",
        "required_level",
        "points_multiplier",
    )
    search_fields = ("translations__name",)
    ordering = ("required_level",)

    @display(description=_("Name"), header=True)
    def name_display(self, obj):
        return header_two_line(
            obj.safe_translation_getter("name", any_language=True),
            image_path=obj.icon.url if obj.icon else None,
            contained=True,
        )


@admin.register(PointsTransaction)
class PointsTransactionAdmin(ExportActionMixin, BaseModelAdmin):
    actions = ["export_csv", "export_xml"]

    list_display = (
        "user",
        "points",
        "transaction_type",
        "reference_order",
        "created_at",
    )
    list_filter = (
        "transaction_type",
        ("user", AutocompleteSelectFilter),
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = (
        "user__email",
        "description",
    )
    list_select_related = ("user", "reference_order")
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    list_per_page = 50

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Referral)
class ReferralAdmin(BaseModelAdmin):
    """Who signed up with whose code, and what came of it. Read only: the
    points are the ledger's, and staff grant by hand on the customer's page
    (``adjust_loyalty_points``)."""

    list_display = (
        "referrer",
        "friend",
        "created_at",
        "outcome",
        "refusal_reason",
        "referrer_points",
        "friend_points",
        "paying_order",
    )
    list_filter = (
        ("reward__refusal", ChoicesDropdownFilter),
        ("referrer", AutocompleteSelectFilter),
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = (
        "referrer__email",
        "friend__email",
        "referrer__referral_code__code",
    )
    list_select_related = ("referrer", "friend", "reward__order")
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    list_per_page = 50
    fields = (
        *list_display,
        "taken_back_at",
        "referrer_points_taken_back",
        "friend_points_taken_back",
    )
    readonly_fields = fields

    @display(
        description=_("Outcome"),
        label={
            "waiting": "info",
            "paid": "success",
            "taken_back": "warning",
            "refused": "danger",
        },
    )
    def outcome(self, obj):
        reward = getattr(obj, "reward", None)
        if reward is None:
            return "waiting", _("Waiting for the friend's first order")
        if reward.taken_back_at:
            return "taken_back", _("Taken back after a refund")
        if reward.referrer_points or reward.friend_points:
            return "paid", _("Paid")
        return "refused", _("Not paid")

    @display(description=_("Why it was not paid"))
    def refusal_reason(self, obj):
        reward = getattr(obj, "reward", None)
        return reward.get_refusal_display() if reward else ""

    @display(description=_("Referrer's points"))
    def referrer_points(self, obj):
        reward = getattr(obj, "reward", None)
        return reward.referrer_points if reward else None

    @display(description=_("Friend's points"))
    def friend_points(self, obj):
        reward = getattr(obj, "reward", None)
        return reward.friend_points if reward else None

    @display(description=_("Order"))
    def paying_order(self, obj):
        reward = getattr(obj, "reward", None)
        return reward.order if reward else None

    @display(description=_("Taken back at"))
    def taken_back_at(self, obj):
        reward = getattr(obj, "reward", None)
        return reward.taken_back_at if reward else None

    @display(description=_("Taken back from the referrer"))
    def referrer_points_taken_back(self, obj):
        reward = getattr(obj, "reward", None)
        return reward.referrer_points_taken_back if reward else None

    @display(description=_("Taken back from the friend"))
    def friend_points_taken_back(self, obj):
        reward = getattr(obj, "reward", None)
        return reward.friend_points_taken_back if reward else None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
