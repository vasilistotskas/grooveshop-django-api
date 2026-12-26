from django import forms
from django.contrib import admin, messages
from django.db.models import Count, Prefetch
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils import formats, translation
from django.utils.translation import gettext_lazy as _
from parler.forms import TranslatableModelForm
from unfold.contrib.filters.admin import (
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.forms import BaseDialogForm
from unfold.sections import TableSection
from unfold.widgets import (
    UnfoldAdminIntegerFieldWidget,
    UnfoldAdminTextInputWidget,
)

from admin.base import BaseModelAdmin, BaseTranslatableAdmin
from admin.bulk import update_each
from admin.displays import money
from admin.export import ExportActionMixin
from admin.filters import RelatedDropdownFilter
from admin.responses import hx_redirect
from core.forms.numbers import TypedIntegerField
from core.utils.codes import random_code
from promotion.activation import activation_problems, problems_of
from promotion.enum import BenefitType, TargetScope
from promotion.managers.redemption import counted_redemption_q
from promotion.models import (
    Promotion,
    PromotionCode,
    PromotionRedemption,
)
from promotion.offer_sync import announce_listing_change, queue_code_refresh


def _generate_code(prefix: str, length: int) -> str:
    random_part = random_code(length)
    return f"{prefix}{random_part}" if prefix else random_part


def _create_codes(
    promotion: Promotion,
    count: int,
    *,
    prefix: str,
    length: int,
    usage_limit: int | None,
) -> int:
    """Insert *count* new random codes; returns how many were created.

    Only the candidates are checked against the table, never the whole
    code list (every code of every promotion used to be loaded to find
    free ones). A code another request inserts between the check and
    the insert is skipped by the unique constraint and replaced on the
    next round.
    """
    made: set[int] = set()
    while len(made) < count:
        candidates = {
            _generate_code(prefix, length) for _ in range(count - len(made))
        }
        taken = set(
            PromotionCode.objects.filter(code__in=candidates).values_list(
                "code", flat=True
            )
        )
        fresh = candidates - taken
        PromotionCode.objects.bulk_create(
            [
                PromotionCode(
                    promotion=promotion, code=code, usage_limit=usage_limit
                )
                for code in fresh
            ],
            ignore_conflicts=True,
        )
        made.update(
            PromotionCode.objects.filter(
                promotion=promotion, code__in=fresh
            ).values_list("pk", flat=True)
        )
    # ``bulk_create`` sends no signal, and the offers listing and a page's
    # button print one of the promotion's codes.
    announce_listing_change([promotion.pk])
    if PromotionCode.objects.publishable().filter(pk__in=made).exists():
        queue_code_refresh([promotion.pk], code_ids=made)
    return len(made)


class GenerateCodesForm(BaseDialogForm):
    count = TypedIntegerField(
        label=_("Number of codes"),
        min_value=1,
        max_value=10000,
        initial=100,
        widget=UnfoldAdminIntegerFieldWidget,
    )
    # Not ``prefix``: a Django form has an attribute of that name.
    code_prefix = forms.CharField(
        label=_("Prefix"),
        max_length=12,
        required=False,
        widget=UnfoldAdminTextInputWidget,
        help_text=_("Optional prefix, e.g. VIP- (uppercased)"),
    )
    length = TypedIntegerField(
        label=_("Random part length"),
        min_value=6,
        max_value=24,
        initial=10,
        widget=UnfoldAdminIntegerFieldWidget,
    )
    usage_limit = TypedIntegerField(
        label=_("Usage limit per code"),
        min_value=1,
        required=False,
        initial=1,
        widget=UnfoldAdminIntegerFieldWidget,
        help_text=_("Empty for unlimited; 1 for single-use codes"),
    )

    def clean_code_prefix(self):
        return (self.cleaned_data.get("code_prefix") or "").strip().upper()


class PromotionAdminForm(TranslatableModelForm):
    """Refuses switching on a promotion that lacks what it needs; a draft
    is saved without it, and one already on is edited whatever it lacks now
    (``promotion.activation``)."""

    # Ten is a percent or an amount in euros.
    judged_together = (("benefit_type", "benefit_value"),)

    def clean(self):
        super().clean()
        cleaned = self.cleaned_data
        saved = self.instance.pk is not None
        # The instance holds what is stored until ``_post_clean``.
        already_on = saved and self.instance.is_active
        if cleaned.get("is_active") and not already_on:
            problems = activation_problems(
                trigger=cleaned.get("trigger", ""),
                target_scope=cleaned.get("target_scope", ""),
                benefit_type=cleaned.get("benefit_type", ""),
                products=len(cleaned.get("products") or ()),
                categories=len(cleaned.get("categories") or ()),
                reward_products=len(cleaned.get("get_products") or ()),
                has_code=saved
                and self.instance.codes.filter(is_active=True).exists(),
            )
            for field, message in problems.items():
                self.add_error(field, message)
        return cleaned


class RedemptionsTableSection(TableSection):
    verbose_name = _("Redemptions")
    height = 300
    related_name = "redemptions"
    fields = ["pk", "order", "user", "email", "amount", "created_at"]


@admin.register(Promotion)
class PromotionAdmin(BaseTranslatableAdmin):
    form = PromotionAdminForm
    list_display = (
        "promotion_name",
        "trigger",
        "benefit_display",
        "show_status",
        "starts_at",
        "ends_at",
        "redemptions_count",
    )
    list_filter = (
        "trigger",
        "benefit_type",
        "target_scope",
        "is_active",
        "stackable",
        ("starts_at", RangeDateTimeFilter),
        ("ends_at", RangeDateTimeFilter),
    )
    search_fields = ("translations__name", "codes__code")
    autocomplete_fields = (
        "products",
        "categories",
        "excluded_products",
        "excluded_categories",
        "get_products",
    )
    list_sections = [RedemptionsTableSection]
    actions = ["activate_promotions", "deactivate_promotions"]
    actions_detail = ["generate_codes", "duplicate_promotion"]

    fieldsets = (
        (
            _("General"),
            {
                "classes": ("tab",),
                "fields": (
                    "name",
                    "description",
                    "trigger",
                    "benefit_type",
                    "benefit_value",
                    "is_active",
                    "starts_at",
                    "ends_at",
                ),
            },
        ),
        (
            _("Benefit Details"),
            {
                "classes": ("tab",),
                "fields": (
                    "buy_quantity",
                    "get_quantity",
                    "get_discount_percent",
                    "get_products",
                ),
                "description": _(
                    "BXGY: buy/get quantities + get-discount percent "
                    "(100 = free); empty reward pool = same products "
                    "as the buy side. FREE_GIFT: set exactly one gift "
                    "product and the gift quantity."
                ),
            },
        ),
        (
            _("Targeting"),
            {
                "classes": ("tab",),
                "fields": (
                    "target_scope",
                    "products",
                    "categories",
                    "excluded_products",
                    "excluded_categories",
                    "exclude_discounted_products",
                ),
            },
        ),
        (
            _("Conditions & Limits"),
            {
                "classes": ("tab",),
                "fields": (
                    "min_subtotal",
                    "min_quantity",
                    "first_order_only",
                    "stackable",
                    "priority",
                    "max_discount_amount",
                    "usage_limit_total",
                    "usage_limit_per_customer",
                ),
            },
        ),
    )

    conditional_fields = {
        "benefit_value": (
            f"benefit_type == '{BenefitType.PERCENTAGE}' || "
            f"benefit_type == '{BenefitType.FIXED_AMOUNT}'"
        ),
        "buy_quantity": f"benefit_type == '{BenefitType.BXGY}'",
        "get_quantity": (
            f"benefit_type == '{BenefitType.BXGY}' || "
            f"benefit_type == '{BenefitType.FREE_GIFT}'"
        ),
        "get_discount_percent": f"benefit_type == '{BenefitType.BXGY}'",
        "get_products": (
            f"benefit_type == '{BenefitType.BXGY}' || "
            f"benefit_type == '{BenefitType.FREE_GIFT}'"
        ),
        "products": f"target_scope == '{TargetScope.PRODUCTS}'",
        "categories": f"target_scope == '{TargetScope.CATEGORIES}'",
    }

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                redemptions_total=Count(
                    "redemptions",
                    filter=counted_redemption_q("redemptions__"),
                    distinct=True,
                )
            )
            .prefetch_related(
                "translations",
                # The redemptions section, newest first, with the page.
                Prefetch(
                    "redemptions",
                    queryset=PromotionRedemption.objects.select_related(
                        "order", "user"
                    ).order_by("-created_at"),
                ),
            )
        )

    @display(description=_("Name"), header=True)
    def promotion_name(self, obj):
        return [
            obj.safe_translation_getter("name", any_language=True) or "—",
            obj.get_target_scope_display(),
        ]

    @display(description=_("Benefit"))
    def benefit_display(self, obj):
        if obj.benefit_type == BenefitType.PERCENTAGE:
            value = formats.number_format(
                obj.benefit_value, decimal_pos=0, use_l10n=True
            )
            return f"-{value}%"
        if obj.benefit_type == BenefitType.FIXED_AMOUNT:
            return f"-{money(obj.benefit_value)}"
        return obj.get_benefit_type_display()

    @display(
        description=_("Status"),
        label={
            "live": "success",
            "scheduled": "info",
            "ended": "warning",
            "draft": "danger",
        },
    )
    def show_status(self, obj):
        state = obj.state
        return state.value, state.label

    @display(description=_("Redemptions"), ordering="redemptions_total")
    def redemptions_count(self, obj):
        return obj.redemptions_total

    @action(
        description=_("Activate selected promotions"), permissions=["change"]
    )
    def activate_promotions(self, request, queryset):
        incomplete = [
            promotion.pk
            for promotion in queryset.filter(is_active=False)
            if problems_of(promotion)
        ]
        updated = update_each(
            queryset.exclude(pk__in=incomplete), is_active=True
        )
        self.message_user(
            request,
            _("%(count)d promotions activated.") % {"count": updated},
            messages.SUCCESS,
        )
        if incomplete:
            self.message_user(
                request,
                _(
                    "%(count)d promotions lack something and stayed off: open "
                    "each one to see what."
                )
                % {"count": len(incomplete)},
                messages.WARNING,
            )

    @action(
        description=_("Deactivate selected promotions"), permissions=["change"]
    )
    def deactivate_promotions(self, request, queryset):
        updated = update_each(queryset, is_active=False)
        self.message_user(
            request,
            _("%(count)d promotions deactivated.") % {"count": updated},
            messages.SUCCESS,
        )

    @action(
        description=_("Generate codes"),
        permissions=["change"],
        icon="confirmation_number",
        dialog=ActionDialog(
            title=_("Bulk-generate coupon codes"),
            description=_(
                "Creates unique random codes attached to this promotion."
            ),
            form_class=GenerateCodesForm,
        ),
    )
    def generate_codes(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        # Dialog actions are invoked as func(request, form, object_id=…)
        # and must answer with an HX-Redirect header — HTMX submits the
        # dialog form and follows the redirect client-side.
        promotion = Promotion.objects.get(pk=object_id)
        data = form.cleaned_data
        created = _create_codes(
            promotion,
            data["count"],
            prefix=data["code_prefix"],
            length=data["length"],
            usage_limit=data.get("usage_limit"),
        )
        self.message_user(
            request,
            _("%(count)d codes generated for %(name)s.")
            % {"count": created, "name": promotion},
            messages.SUCCESS,
        )
        return HttpResponse(
            headers={
                "HX-Redirect": reverse(
                    f"{self.admin_site.name}:promotion_promotion_change",
                    args=[object_id],
                ),
            }
        )

    @action(
        description=_("Duplicate"),
        icon="content_copy",
        permissions=["duplicate"],
        dialog=ActionDialog(
            title=_("Duplicate the promotion"),
            description=_(
                "Creates an inactive copy of this promotion, with its translations, "
                "products and categories, and opens it."
            ),
        ),
    )
    def duplicate_promotion(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        source = Promotion.objects.prefetch_related(
            "translations", "products", "categories"
        ).get(pk=object_id)
        clone = Promotion.objects.create(
            trigger=source.trigger,
            benefit_type=source.benefit_type,
            benefit_value=source.benefit_value,
            target_scope=source.target_scope,
            min_subtotal=source.min_subtotal,
            min_quantity=source.min_quantity,
            first_order_only=source.first_order_only,
            exclude_discounted_products=source.exclude_discounted_products,
            buy_quantity=source.buy_quantity,
            get_quantity=source.get_quantity,
            get_discount_percent=source.get_discount_percent,
            is_active=False,
            starts_at=source.starts_at,
            ends_at=source.ends_at,
            stackable=source.stackable,
            priority=source.priority,
            max_discount_amount=source.max_discount_amount,
            usage_limit_total=source.usage_limit_total,
            usage_limit_per_customer=source.usage_limit_per_customer,
        )
        for source_translation in source.translations.all():
            # The marker is part of the name in that language.
            with translation.override(source_translation.language_code):
                name = _("%(name)s (copy)") % {"name": source_translation.name}
            clone.translations.create(
                language_code=source_translation.language_code,
                name=name,
                description=source_translation.description,
            )
        clone.products.set(source.products.all())
        clone.categories.set(source.categories.all())
        clone.excluded_products.set(source.excluded_products.all())
        clone.excluded_categories.set(source.excluded_categories.all())
        clone.get_products.set(source.get_products.all())
        self.message_user(
            request,
            _("Promotion duplicated as an inactive draft."),
            messages.SUCCESS,
        )
        return hx_redirect(
            reverse("admin:promotion_promotion_change", args=[clone.pk])
        )

    def has_duplicate_permission(self, request, object_id=None) -> bool:
        """A copy is a new promotion, so it asks what adding one asks.
        Not ``permissions=["add"]``: Unfold hands a detail action's
        permission the object id, which ``has_add_permission`` does not
        take."""
        return self.has_add_permission(request)


@admin.register(PromotionCode)
class PromotionCodeAdmin(ExportActionMixin, BaseModelAdmin):
    actions = ["export_csv", "export_xml"]

    prefetch_translations = ("promotion__translations",)
    list_display = (
        "code",
        "promotion",
        "usage_limit",
        "assigned_to",
        "assigned_to_email",
        "is_active",
        "owner_deleted",
        "created_at",
    )
    readonly_fields = ("owner_deleted",)
    list_filter = (
        "is_active",
        ("promotion", RelatedDropdownFilter),
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("code", "assigned_to__email", "assigned_to_email")
    autocomplete_fields = ("promotion", "assigned_to")
    list_select_related = ("promotion", "assigned_to")
    ordering = ("-created_at",)
    list_per_page = 50


@admin.register(PromotionRedemption)
class PromotionRedemptionAdmin(ExportActionMixin, BaseModelAdmin):
    actions = ["export_csv", "export_xml"]

    prefetch_translations = ("promotion__translations",)
    list_display = (
        "promotion",
        "code",
        "order",
        "user",
        "email",
        "amount",
        "created_at",
    )
    list_filter = (
        ("promotion", RelatedDropdownFilter),
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("email", "user__email", "code__code")
    list_select_related = ("promotion", "code", "order", "user")
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    list_per_page = 50

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
