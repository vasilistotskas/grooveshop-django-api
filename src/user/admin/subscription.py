"""The newsletter admins: topics and who is subscribed to them."""

from django.contrib import admin
from django.db import transaction
from django.db.models import Count, Q
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import (
    DropdownFilter,
    RangeDateTimeFilter,
)
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin, BaseTranslatableAdmin
from admin.displays import (
    choice_label,
    format_dt,
)
from admin.filters import RelatedDropdownFilter
from emails import optout
from emails.models import EVERY_MARKETING_TYPE, EmailOptOut
from user.models.subscription import SubscriptionTopic, UserSubscription
from user.services.subscription import (
    dispatch_confirmation,
)

# ── Local (single-app) TextChoices variant maps ────────────────────────

SUBSCRIPTION_TOPIC_CATEGORY_VARIANT: dict[str, str] = {
    SubscriptionTopic.TopicCategory.MARKETING: "warning",
    SubscriptionTopic.TopicCategory.PRODUCT: "info",
    SubscriptionTopic.TopicCategory.ACCOUNT: "success",
    SubscriptionTopic.TopicCategory.SYSTEM: "danger",
    SubscriptionTopic.TopicCategory.NEWSLETTER: "primary",
    SubscriptionTopic.TopicCategory.PROMOTIONAL: "warning",
    SubscriptionTopic.TopicCategory.OTHER: "default",
}

USER_SUBSCRIPTION_STATUS_VARIANT: dict[str, str] = {
    UserSubscription.SubscriptionStatus.ACTIVE: "success",
    UserSubscription.SubscriptionStatus.PENDING: "warning",
    UserSubscription.SubscriptionStatus.UNSUBSCRIBED: "danger",
    UserSubscription.SubscriptionStatus.BOUNCED: "primary",
}


class TopicCategoryFilter(DropdownFilter):
    title = _("Topic Category")
    parameter_name = "topic_category"

    def lookups(self, request, model_admin):
        return SubscriptionTopic.TopicCategory.choices

    def queryset(self, request, queryset):
        v = self.value()
        return queryset.filter(topic__category=v) if v else queryset


class SubscriberKindFilter(DropdownFilter):
    title = _("Subscriber")
    parameter_name = "subscriber_kind"

    def lookups(self, request, model_admin):
        return [
            ("account", _("Account")),
            ("guest", _("Guest (email only)")),
        ]

    def queryset(self, request, queryset):
        v = self.value()
        if v == "account":
            return queryset.filter(user__isnull=False)
        if v == "guest":
            return queryset.filter(user__isnull=True)
        return queryset


def _locked(queryset):
    """*queryset* with its own rows locked. A changelist action's queryset
    joins ``list_select_related``, and PostgreSQL refuses ``FOR UPDATE`` on
    the nullable side of that join (a guest subscription has no user)."""
    return queryset.select_for_update(of=("self",))


@admin.register(SubscriptionTopic)
class SubscriptionTopicAdmin(BaseTranslatableAdmin):
    # Override: this admin's list is intentionally narrow (fixed-width
    # for scanning of the small ~10-row topic catalogue).
    list_fullwidth = False

    list_display = [
        "name_display",
        "category_label",
        "is_active",
        "is_default",
        "requires_confirmation",
        "subscriber_metrics",
        "created_at",
    ]
    list_filter = [
        "category",
        "is_active",
        "is_default",
        "requires_confirmation",
        ("created_at", RangeDateTimeFilter),
    ]
    search_fields = ["translations__name", "slug", "translations__description"]
    readonly_fields = [
        "uuid",
        "created_at",
        "updated_at",
        "subscriber_metrics",
        "last_campaign",
    ]
    # ``get_queryset`` annotates ``Count`` aggregates, which otherwise
    # strips the model's default ``Meta.ordering`` from the query.
    ordering = ("-created_at",)

    fieldsets = (
        (
            _("Topic Information"),
            {
                "fields": (
                    "name",
                    "slug",
                    "description",
                    "category",
                    "last_campaign",
                ),
            },
        ),
        (
            _("Settings"),
            {
                "fields": ("is_active", "is_default", "requires_confirmation"),
            },
        ),
        (
            _("System Information"),
            {
                "fields": (
                    "uuid",
                    "created_at",
                    "updated_at",
                    "subscriber_metrics",
                ),
                "classes": ("collapse",),
            },
        ),
    )

    category_label = choice_label(
        "category",
        variants=SUBSCRIPTION_TOPIC_CATEGORY_VARIANT,
        description=_("Category"),
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.annotate(
            active_subscribers=Count(
                "subscribers",
                filter=Q(
                    subscribers__status=UserSubscription.SubscriptionStatus.ACTIVE
                ),
            ),
            total_subscribers=Count("subscribers"),
        )

    @display(description=_("Topic"), ordering="slug")
    def name_display(self, obj):
        name = obj.safe_translation_getter("name", any_language=True) or _(
            "Unnamed Topic"
        )
        return f"{name} ({obj.slug})"

    @display(description=_("Subscribers"))
    def subscriber_metrics(self, obj):
        return _("%(active)d/%(total)d active") % {
            "active": getattr(obj, "active_subscribers", 0),
            "total": getattr(obj, "total_subscribers", 0),
        }

    @display(description=_("Last campaign"))
    def last_campaign(self, obj):
        campaign = (
            obj.campaigns.filter(started_at__isnull=False)
            .order_by("-started_at")
            .first()
            if obj.pk
            else None
        )
        if campaign is None:
            return "-"
        return format_html(
            '<a href="{}">{}</a>, {}',
            reverse(
                "admin:newsletter_newslettercampaign_change", args=[campaign.pk]
            ),
            campaign,
            format_dt(campaign.started_at),
        )


@admin.register(UserSubscription)
class UserSubscriptionAdmin(BaseModelAdmin):
    prefetch_translations = ("topic__translations",)
    list_display = [
        "subscription_info",
        "user_info",
        "topic_info",
        "status_label",
        "source",
        "subscription_dates",
        "created_at",
    ]
    date_hierarchy = "created_at"

    list_filter = [
        "status",
        "source",
        SubscriberKindFilter,
        TopicCategoryFilter,
        ("topic", RelatedDropdownFilter),
        ("subscribed_at", RangeDateTimeFilter),
        ("unsubscribed_at", RangeDateTimeFilter),
    ]
    search_fields = [
        "email",
        "user__email",
        "user__username",
        "topic__translations__name",
        "user__first_name",
        "user__last_name",
    ]
    # The consent and confirmation fields are EVIDENCE — what the
    # subscriber agreed to, when and from where. Nobody edits evidence.
    #
    # ``status`` is read-only too, and so are who and what the row is
    # about: the ONLY way to ACTIVE is the subscriber's own confirmation
    # click (``UserSubscription.confirm``). An operator switching a row
    # to ACTIVE — or moving an active row to another topic or address —
    # would be a consent nobody gave. What staff can do is resend the
    # confirmation, and unsubscribe.
    readonly_fields = [
        "user",
        "email",
        "topic",
        "status",
        "subscribed_at",
        "unsubscribed_at",
        "created_at",
        "updated_at",
        "confirmation_token",
        "source",
        "language",
        "consent_text",
        "consent_ip",
        "consent_user_agent",
        "consented_at",
        "confirmation_sent_at",
        "already_subscribed_notice_sent_at",
        "confirmed_at",
        "confirmed_ip",
    ]
    list_select_related = ["user", "topic"]

    actions = ["resend_confirmation", "deactivate_subscriptions"]

    fieldsets = (
        (
            _("Subscription Details"),
            {
                "fields": (
                    "user",
                    "email",
                    "topic",
                    "status",
                    "source",
                    "language",
                ),
            },
        ),
        (
            _("Consent"),
            {
                "fields": (
                    "consent_text",
                    "consent_ip",
                    "consent_user_agent",
                    "consented_at",
                    "confirmation_sent_at",
                    "already_subscribed_notice_sent_at",
                    "confirmed_at",
                    "confirmed_ip",
                ),
            },
        ),
        (
            _("Timestamps"),
            {
                "fields": (
                    "subscribed_at",
                    "unsubscribed_at",
                    "created_at",
                    "updated_at",
                ),
            },
        ),
        (
            _("Additional Data"),
            {
                "fields": ("confirmation_token", "metadata"),
                "classes": ("collapse",),
            },
        ),
    )

    status_label = choice_label(
        "status",
        variants=USER_SUBSCRIPTION_STATUS_VARIANT,
        description=_("Status"),
    )

    @display(description=_("Subscription"), ordering="created_at")
    def subscription_info(self, obj):
        return (
            f"#{obj.id} — {format_dt(obj.created_at, fmt='SHORT_DATE_FORMAT')}"
        )

    @display(description=_("User"))
    def user_info(self, obj):
        if obj.user is None:
            return f"{_('Guest')} ({obj.email})"
        name = obj.user.full_name or obj.user.username or _("Anonymous")
        return f"{name} ({obj.user.email})"

    @display(description=_("Topic"))
    def topic_info(self, obj):
        name = obj.topic.safe_translation_getter(
            "name", any_language=True
        ) or _("Unnamed Topic")
        return f"{name} ({obj.topic.get_category_display()})"

    @display(description=_("Dates"))
    def subscription_dates(self, obj):
        if obj.unsubscribed_at:
            return _("Subscribed %(sub)s · Unsubscribed %(unsub)s") % {
                "sub": format_dt(obj.subscribed_at),
                "unsub": format_dt(obj.unsubscribed_at),
            }
        return _("Subscribed %(sub)s") % {"sub": format_dt(obj.subscribed_at)}

    def has_add_permission(self, request):
        # Subscriptions are made by subscribers (account, signup, the
        # newsletter form), never typed in: an added row would carry no
        # consent at all.
        return False

    @action(
        description=_("Resend confirmation"),
        permissions=["change"],
        variant=ActionVariant.INFO,
        icon="forward_to_inbox",
    )
    def resend_confirmation(self, request, queryset):
        # PENDING rows only: a fresh link (the old one stops working)
        # and its email. Nothing here makes a row ACTIVE — only the
        # subscriber's click does.
        sent = 0
        with transaction.atomic():
            for subscription in _locked(queryset).filter(
                status=UserSubscription.SubscriptionStatus.PENDING
            ):
                # Nobody asked for this mail: an address that stopped all
                # marketing is not written to on the store's own motion.
                if EmailOptOut.objects.filter(
                    address_hash=optout.address_hash(
                        subscription.recipient_email
                    ),
                    type_key=EVERY_MARKETING_TYPE,
                ).exists():
                    continue
                subscription.arm_confirmation()
                subscription.save(
                    update_fields=[
                        "status",
                        "confirmation_token",
                        "confirmation_sent_at",
                        "confirmed_at",
                        "confirmed_ip",
                        "unsubscribed_at",
                        "updated_at",
                    ]
                )
                dispatch_confirmation(subscription)
                sent += 1
        self.message_user(
            request,
            _("%(count)d confirmation emails were queued.") % {"count": sent},
        )

    @action(
        description=_("Deactivate selected subscriptions"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="cancel",
    )
    def deactivate_subscriptions(self, request, queryset):
        # ``unsubscribe`` is the one rule for ending a subscription; a
        # queryset update would leave ``updated_at`` where it was.
        updated = 0
        with transaction.atomic():
            for subscription in _locked(queryset).filter(
                status=UserSubscription.SubscriptionStatus.ACTIVE
            ):
                subscription.unsubscribe()
                updated += 1
        self.message_user(
            request,
            _("%(count)d subscriptions were deactivated.") % {"count": updated},
        )
