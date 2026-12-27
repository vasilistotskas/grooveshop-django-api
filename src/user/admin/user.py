"""The customer account admin: its filters, inlines, loyalty dialog and
orders dataset.
"""

from django import forms, urls
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils.html import format_html_join
from django.utils.translation import gettext_lazy as _
from unfold.admin import TabularInline
from unfold.contrib.filters.admin import (
    AutocompleteSelectFilter,
    DropdownFilter,
    RangeDateFilter,
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.datasets import BaseDataset
from unfold.decorators import action, display
from unfold.forms import (
    AdminPasswordChangeForm,
    BaseDialogForm,
)
from unfold.widgets import (
    UnfoldAdminIntegerFieldWidget,
    UnfoldAdminTextInputWidget,
)

from admin.base import BaseModelAdmin
from admin.datasets import RelatedDatasetAdmin
from admin.displays import (
    ORDER_STATUS_VARIANT,
    PAYMENT_STATUS_VARIANT,
    choice_label,
    format_dt,
    header_two_line,
    relative_time,
)
from admin.export import ExportActionMixin
from admin.features import Gate, store_features
from admin.filters import NumberRangeListFilter
from admin.mixins import FeatureInline
from cart.models import Cart
from core.forms.numbers import TypedIntegerField
from emails import optout
from emails.models import EmailOptOut
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from loyalty.services import LoyaltyService
from order.models import Order
from tenant.membership import is_platform_superuser
from user.admin.subscription import format_refused_marketing
from user.forms import UserAccountChangeForm, UserAccountCreationForm
from user.models import UserAccount
from user.models.address import UserAddress
from user.models.subscription import UserSubscription
from user.services.purchase_selection import object_to_choosing_by_purchases
from user.services.subscription import (
    opt_out_of_marketing,
)


class SubscriptionCountFilter(NumberRangeListFilter):
    """Over ``subscription_count``, which ``UserAdmin`` always annotates."""

    title = _("Subscription Count")
    parameter_name = "subscription_count"
    whole_numbers = True


class AddressCountFilter(NumberRangeListFilter):
    """Over ``address_count``, which ``UserAdmin`` always annotates."""

    title = _("Address Count")
    parameter_name = "address_count"
    whole_numbers = True


class UserStatusFilter(DropdownFilter):
    title = _("User Status")
    parameter_name = "user_status"

    def lookups(self, request, model_admin):
        lookups = [
            ("active_staff", _("Active Staff")),
            ("active_regular", _("Active Regular Users")),
            ("inactive", _("Inactive Users")),
            ("superuser", _("Super Users")),
        ]
        if store_features(request).shows_records(request, "newsletter"):
            lookups += [
                ("with_subscriptions", _("Users with Subscriptions")),
                ("no_subscriptions", _("Users without Subscriptions")),
            ]
        return lookups

    def queryset(self, request, queryset):
        v = self.value()
        if v == "active_staff":
            return queryset.filter(is_active=True, is_staff=True)
        if v == "active_regular":
            return queryset.filter(
                is_active=True, is_staff=False, is_superuser=False
            )
        if v == "inactive":
            return queryset.filter(is_active=False)
        if v == "superuser":
            return queryset.filter(is_superuser=True)
        if v == "with_subscriptions":
            return queryset.filter(subscriptions__isnull=False).distinct()
        if v == "no_subscriptions":
            return queryset.filter(subscriptions__isnull=True)
        return queryset


class SocialMediaFilter(DropdownFilter):
    title = _("Social Media Presence")
    parameter_name = "social_media"

    def lookups(self, request, model_admin):
        return [
            ("has_website", _("Has Website")),
            ("has_social", _("Has Social Media")),
            ("no_social", _("No Social Media")),
        ]

    def queryset(self, request, queryset):
        v = self.value()
        if v == "has_website":
            return queryset.exclude(website="")
        if v == "has_social":
            return queryset.filter(
                Q(twitter__gt="")
                | Q(linkedin__gt="")
                | Q(facebook__gt="")
                | Q(instagram__gt="")
                | Q(youtube__gt="")
                | Q(github__gt="")
            )
        if v == "no_social":
            return queryset.filter(
                website="",
                twitter="",
                linkedin="",
                facebook="",
                instagram="",
                youtube="",
                github="",
            )
        return queryset


class UserAddressInline(TabularInline):
    model = UserAddress
    extra = 0
    per_page = 15
    fields = (
        "title",
        "first_name",
        "last_name",
        "city",
        "country",
        "is_main",
        "phone",
    )
    readonly_fields = ("created_at",)
    show_change_link = True
    tab = True


class UserSubscriptionInline(FeatureInline, TabularInline):
    feature = "newsletter"
    model = UserSubscription
    extra = 0
    per_page = 15
    fields = ("topic", "status", "subscribed_at", "unsubscribed_at")
    # Read-only for the same reason as UserSubscriptionAdmin: a status
    # an operator sets is a consent nobody gave. The change link leads
    # to the subscription's own page and its actions.
    readonly_fields = fields
    show_change_link = True
    tab = True

    def has_add_permission(self, request, obj=None):
        return False


class AdjustLoyaltyPointsForm(BaseDialogForm):
    points = TypedIntegerField(
        label=_("Points"),
        min_value=-10000,
        max_value=10000,
        widget=UnfoldAdminIntegerFieldWidget,
        help_text=_("Positive awards points, negative removes them"),
    )
    reason = forms.CharField(
        label=_("Reason"),
        max_length=255,
        widget=UnfoldAdminTextInputWidget,
        help_text=_("Recorded on the points ledger"),
    )


class CustomerOrderDatasetAdmin(RelatedDatasetAdmin):
    parent_field = "user"
    list_display = (
        "id",
        "status_label",
        "payment_status_label",
        "amount_due",
        "created_at",
    )
    list_display_links = ("id",)
    ordering = ("-created_at",)

    status_label = choice_label(
        "status", variants=ORDER_STATUS_VARIANT, description=_("Status")
    )
    payment_status_label = choice_label(
        "payment_status",
        variants=PAYMENT_STATUS_VARIANT,
        description=_("Payment"),
    )


class CustomerOrderDataset(BaseDataset):
    model = Order
    model_admin = CustomerOrderDatasetAdmin
    title = _("Orders")
    tab = True


# The customer's points and level: the surface of ``loyalty`` on a customer.
LOYALTY_FIELDS = (
    "loyalty_points_balance",
    "loyalty_total_xp",
    "loyalty_level",
    "loyalty_tier_name",
)


@admin.register(UserAccount)
class UserAdmin(ExportActionMixin, BaseModelAdmin):
    actions = ["export_csv", "export_xml"]
    # A "no" there is no customer the store may write to: what an address
    # refused is in ``EmailOptOut``.
    export_exclude_fields = ExportActionMixin.export_exclude_fields | {
        "recorded_marketing_refusal"
    }

    # Off the loyalty programme, a customer shows its points only if it
    # earned any; the newsletter filter only while there are subscriptions.
    feature_gates = (
        Gate(
            "loyalty",
            fields=LOYALTY_FIELDS,
            data=Q(total_xp__gt=0) | Q(points_transactions__isnull=False),
        ),
        Gate("newsletter", filters=(SubscriptionCountFilter,)),
    )

    form = UserAccountChangeForm
    # Generates a handle when the operator leaves ``username``
    # blank, matching what ``UserAccountManager.create_user``
    # already does for signups. See ``src/user/forms.py``.
    add_form = UserAccountCreationForm
    change_password_form = AdminPasswordChangeForm

    list_display = [
        "identity",
        "contact_info_display",
        "location_display",
        "is_active",
        "is_staff",
        "is_superuser",
        "social_links_display",
        "engagement_metrics",
        "last_activity",
        "created_at",
    ]
    card_columns = (
        "identity",
        "contact_info_display",
        "last_activity",
        "created_at",
    )

    list_filter = [
        UserStatusFilter,
        SocialMediaFilter,
        "is_active",
        "is_staff",
        "is_superuser",
        ("country", AutocompleteSelectFilter),
        ("region", AutocompleteSelectFilter),
        SubscriptionCountFilter,
        AddressCountFilter,
        ("created_at", RangeDateTimeFilter),
        ("updated_at", RangeDateTimeFilter),
        ("birth_date", RangeDateFilter),
    ]

    search_fields = [
        "email",
        "username",
        "first_name",
        "last_name",
        "phone",
        "city",
        "address",
        "bio",
    ]
    search_help_text = _(
        "Search by email, username, name, phone, city, address, or bio."
    )

    list_select_related = ["country", "region"]
    readonly_fields = [
        "id",
        "created_at",
        "updated_at",
        "engagement_metrics",
        "refused_marketing",
        "social_links_summary",
        *LOYALTY_FIELDS,
    ]

    # Fields that hand out privilege. Only a superuser may set them.
    #
    # On a tenant host this admin edits that store's CUSTOMERS (``user``
    # is in both SHARED_APPS and TENANT_APPS, and the tenant copy wins
    # on the search path). A store operator holding
    # ``user.change_useraccount`` could otherwise tick ``is_staff`` on
    # any customer — and DRF's ``IsAdminUser`` is exactly
    # ``user.is_staff``, so that is an API-admin grant, not a cosmetic
    # flag. ``groups``/``user_permissions`` are listed for the same
    # reason: they are the other route to the same privilege.
    PRIVILEGE_FIELDS = (
        "is_staff",
        "is_superuser",
        "groups",
        "user_permissions",
    )

    # A customer's email is how they sign in and reset their password,
    # so a store user who could change it could take the account over.
    # Entered when a customer is created; changed only by the customer.
    IDENTITY_FIELDS = ("email",)

    def get_readonly_fields(self, request, obj=None):
        readonly = tuple(super().get_readonly_fields(request, obj))
        if obj is not None and obj.marketing_opted_out_at is not None:
            readonly += ("marketing_opted_out_at",)
        if getattr(request.user, "is_superuser", False):
            return readonly
        identity = self.IDENTITY_FIELDS if obj is not None else ()
        return readonly + self.PRIVILEGE_FIELDS + identity

    ordering = ["-created_at"]
    date_hierarchy = "created_at"

    fieldsets = (
        (
            _("Account"),
            {
                "classes": ("tab",),
                "fields": (
                    "email",
                    "username",
                    "password",
                ),
            },
        ),
        (
            _("Profile"),
            {
                "classes": ("tab",),
                "fields": (
                    "first_name",
                    "last_name",
                    "phone",
                    "birth_date",
                    "image",
                    "bio",
                ),
            },
        ),
        (
            _("Address"),
            {
                "classes": ("tab",),
                "fields": (
                    "address",
                    "city",
                    "zipcode",
                    "place",
                    "country",
                    "region",
                ),
            },
        ),
        (
            _("Social"),
            {
                "classes": ("tab",),
                "fields": (
                    "website",
                    "linkedin",
                    "github",
                    "twitter",
                    "facebook",
                    "instagram",
                    "youtube",
                    "social_links_summary",
                ),
            },
        ),
        (
            _("Permissions"),
            {
                "classes": ("tab",),
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                ),
            },
        ),
        (
            _("Loyalty"),
            {
                "classes": ("tab",),
                "fields": LOYALTY_FIELDS,
            },
        ),
        (
            _("Engagement"),
            {
                "classes": ("tab",),
                "fields": (
                    "engagement_metrics",
                    "marketing_opted_out_at",
                    "refused_marketing",
                    "id",
                    "created_at",
                    "updated_at",
                ),
            },
        ),
    )

    add_fieldsets = (
        (
            None,
            {
                "fields": ("email", "username", "password1", "password2"),
            },
        ),
    )
    inlines = [UserAddressInline, UserSubscriptionInline]
    change_form_datasets = [CustomerOrderDataset]

    def get_form(self, request, obj=None, change=False, **kwargs):
        # Unfold's ``ModelAdmin.get_fieldsets`` swaps in ``add_fieldsets``
        # (password1/password2) when adding, but the base ``get_form``
        # never swaps ``self.form`` for ``self.add_form`` — so the add
        # view built its ModelForm off ``UserAccountChangeForm``
        # (``Meta.fields = "__all__"``) while the computed ``fields``
        # list already included password1/password2, which aren't
        # model fields -> ``FieldError``. Mirrors
        # ``django.contrib.auth.admin.UserAdmin.get_form``.
        if obj is None:
            kwargs.setdefault("form", self.add_form)
        return super().get_form(request, obj, change=change, **kwargs)

    def delete_model(self, request, obj) -> None:
        # In the delete page's transaction.
        Cart.lock_rows_of_accounts([obj.pk])
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset) -> None:
        # Read once: an account that joins a "select all" once the carts
        # are locked has a cart that is not.
        pks = list(queryset.values_list("pk", flat=True))
        with transaction.atomic():
            Cart.lock_rows_of_accounts(pks)
            super().delete_queryset(request, queryset.filter(pk__in=pks))

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change and "marketing_opted_out_at" in form.changed_data:
            # The flag is account state; what stops the mail is
            # ``EmailOptOut``. Staff RECORD an objection the customer made
            # by phone or email; the field is read-only once set, because
            # only the customer can lift it.
            opt_out_of_marketing(
                optout.address_hash(obj.email),
                account_pk=obj.pk,
                source=EmailOptOut.Source.STAFF,
            )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.annotate(
            subscription_count=Count("subscriptions", distinct=True),
            address_count=Count("addresses", distinct=True),
            active_subscription_count=Count(
                "subscriptions",
                filter=Q(
                    subscriptions__status=(
                        UserSubscription.SubscriptionStatus.ACTIVE
                    )
                ),
                distinct=True,
            ),
        ).prefetch_related("subscriptions__topic", "addresses")

    @display(description=_("User"), header=True, ordering="last_name")
    def identity(self, obj):
        image_path = obj.image.url if obj.image else None
        return header_two_line(
            obj.full_name or obj.username or str(_("Anonymous")),
            obj.email,
            image_path=image_path,
        )

    @display(description=_("Contact"))
    def contact_info_display(self, obj):
        parts = [str(p) for p in (obj.phone, obj.username) if p]
        return " · ".join(parts) if parts else _("No contact info")

    @display(description=_("Location"))
    def location_display(self, obj):
        parts = [
            p for p in (obj.city, str(obj.country) if obj.country else "") if p
        ]
        return ", ".join(parts) if parts else _("No location")

    @display(description=_("Social"))
    def social_links_display(self, obj):
        platforms = [
            name
            for field, name in (
                ("website", _("Website")),
                ("linkedin", "LinkedIn"),
                ("github", "GitHub"),
                ("twitter", "Twitter"),
            )
            if getattr(obj, field)
        ]
        return ", ".join(str(p) for p in platforms) if platforms else "—"

    @display(description=_("Engagement"))
    def engagement_metrics(self, obj):
        return _("%(active)d/%(subs)d subscriptions · %(addrs)d addresses") % {
            "active": getattr(obj, "active_subscription_count", 0),
            "subs": getattr(obj, "subscription_count", 0),
            "addrs": getattr(obj, "address_count", 0),
        }

    @display(description=_("Refused marketing email"))
    def refused_marketing(self, obj):
        """What the account's address refused, where and when. Beside
        ``marketing_opted_out_at``, which is empty for a customer who
        refused only a part."""
        return format_refused_marketing(obj.email)

    @display(description=_("Last Activity"), ordering="updated_at")
    def last_activity(self, obj):
        return f"{format_dt(obj.updated_at)} ({relative_time(obj.updated_at)})"

    @display(description=_("Social Links Summary"))
    def social_links_summary(self, obj):
        fields = {
            "website": "Website",
            "linkedin": "LinkedIn",
            "github": "GitHub",
            "twitter": "Twitter",
            "facebook": "Facebook",
            "instagram": "Instagram",
            "youtube": "YouTube",
        }
        links = [
            (getattr(obj, field), name)
            for field, name in fields.items()
            if getattr(obj, field)
        ]
        if not links:
            return _("No social media links")
        return format_html_join(
            ", ",
            '<a href="{}" target="_blank" rel="noopener">{}</a>',
            links,
        )

    @display(description=_("Points Balance"))
    def loyalty_points_balance(self, obj):
        return _("%(balance)d points") % {
            "balance": LoyaltyService.get_user_balance(obj)
        }

    @display(description=_("Total XP"))
    def loyalty_total_xp(self, obj):
        return _("%(xp)d XP") % {"xp": obj.total_xp}

    @display(description=_("Level"))
    def loyalty_level(self, obj):
        return _("Level %(level)d") % {
            "level": LoyaltyService.get_user_level(obj)
        }

    @display(description=_("Tier"))
    def loyalty_tier_name(self, obj):
        tier = LoyaltyService.get_user_tier(obj)
        return str(tier) if tier else _("No tier")

    @action(
        description=_("Adjust loyalty points"),
        permissions=["change", "adjust_loyalty_points"],
        icon="loyalty",
        dialog=ActionDialog(
            title=_("Adjust loyalty points"),
            description=_(
                "Writes an adjustment row on the customer's points ledger; "
                "it cannot be undone, only offset by another adjustment."
            ),
            form_class=AdjustLoyaltyPointsForm,
        ),
    )
    def adjust_loyalty_points(
        self, request, form, object_id=None, **kwargs
    ) -> HttpResponse:
        user = UserAccount.objects.get(pk=object_id)
        points = form.cleaned_data["points"]
        PointsTransaction.objects.create(
            user=user,
            points=points,
            transaction_type=TransactionType.ADJUST,
            description=form.cleaned_data["reason"],
            created_by=request.user,
        )
        self.message_user(
            request,
            _("%(user)s received a %(points)d loyalty points adjustment.")
            % {"user": user, "points": points},
            messages.SUCCESS,
        )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    f"{self.admin_site.name}:user_useraccount_change",
                    args=[object_id],
                ),
            }
        )

    def has_adjust_loyalty_points_permission(self, request, object_id=None):
        """Points are money-like: only a platform superuser adjusts
        them by hand, and only while the programme is live: an
        adjustment is a record, created only for a live feature."""
        return is_platform_superuser(request.user) and store_features(
            request
        ).live("loyalty")

    @action(
        description=_("Record objection to selection by purchases"),
        url_path="object-to-purchase-selection",
        permissions=["change", "object_to_purchase_selection"],
        icon="block",
        dialog=ActionDialog(
            title=_("Record objection to selection by purchases"),
            description=_(
                "Records that this customer objects to being chosen for a "
                "newsletter campaign by what they bought. Their newsletter "
                "subscriptions and other emails are not affected. Only the "
                "customer can lift this objection."
            ),
        ),
    )
    def object_to_purchase_selection(
        self, request, form, object_id=None, **kwargs
    ) -> HttpResponse:
        user = (
            self.get_object(request, str(object_id))
            if object_id is not None
            else None
        )
        if user is None:
            messages.error(request, _("Customer not found."))
            return HttpResponse(
                headers={
                    "HX-Redirect": urls.reverse(
                        f"{self.admin_site.name}:user_useraccount_changelist"
                    )
                }
            )
        recorded = object_to_choosing_by_purchases(
            user.email,
            account_pk=user.pk,
            source=EmailOptOut.Source.STAFF,
        )
        if recorded:
            self.message_user(
                request,
                _(
                    "Recorded objection to choosing newsletters by purchases "
                    "for %(email)s."
                )
                % {"email": user.email},
                messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                _(
                    "%(email)s already objected to choosing newsletters by "
                    "purchases."
                )
                % {"email": user.email},
                messages.INFO,
            )
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    f"{self.admin_site.name}:user_useraccount_change",
                    args=[object_id],
                ),
            }
        )

    def has_object_to_purchase_selection_permission(
        self, request, object_id=None
    ) -> bool:
        if not object_id or not str(object_id).isdecimal():
            return False
        email = (
            UserAccount.objects.filter(pk=object_id)
            .values_list("email", flat=True)
            .first()
        )
        return bool(email) and not optout.is_choosing_by_purchases_refused(
            email
        )

    actions_detail = ["adjust_loyalty_points", "object_to_purchase_selection"]
