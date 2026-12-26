"""The control plane's account admin: platform identities and the stores
they belong to.
"""

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.forms.models import BaseInlineFormSet
from django.utils.html import format_html_join
from django.utils.translation import gettext_lazy as _
from unfold.admin import TabularInline
from unfold.contrib.filters.admin import (
    DropdownFilter,
)
from unfold.decorators import display

from tenant.deletion import PublicSchemaDeletionMixin
from tenant.models import UserTenantMembership
from tenant.role_scopes import selectable_roles
from user.admin.user import UserAdmin


class PlatformIdentityKindFilter(DropdownFilter):
    """Who a platform identity is: an operator, a store's staff, or
    nobody any more (no superuser flag and no active store role)."""

    title = _("Kind")
    parameter_name = "kind"

    def lookups(self, request, model_admin):
        return [
            ("superuser", _("Platform superusers")),
            ("store_staff", _("Store staff")),
            ("dormant", _("Dormant")),
        ]

    def queryset(self, request, queryset):
        active_role = Q(tenant_memberships__is_active=True)
        if self.value() == "superuser":
            return queryset.filter(is_superuser=True)
        if self.value() == "store_staff":
            return queryset.filter(active_role).distinct()
        if self.value() == "dormant":
            return queryset.filter(is_superuser=False).exclude(active_role)
        return queryset


class TenantMembershipFormSet(BaseInlineFormSet):
    """Removing a row must not strip a store of its last active owner.

    A changed row is checked by ``UserTenantMembership.clean``; a deleted
    one never reaches validation, and the model refuses it only when the
    delete runs, which the page would answer with a 500.
    """

    def clean(self):
        super().clean()
        if any(
            form.instance.is_last_active_owner for form in self.deleted_forms
        ):
            raise ValidationError(
                _("A store must keep at least one active owner."),
                code="last_owner",
            )


class TenantMembershipInline(TabularInline):
    model = UserTenantMembership
    formset = TenantMembershipFormSet
    fk_name = "user"
    fields = ("tenant", "role", "is_active")
    autocomplete_fields = ("tenant",)
    extra = 0
    verbose_name = _("Store role")
    verbose_name_plural = _("Store roles")

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        """A role is a decision: nothing is preselected."""
        if db_field.name == "role":
            kwargs["choices"] = selectable_roles()
        return super().formfield_for_choice_field(db_field, request, **kwargs)


class PlatformUserAdmin(PublicSchemaDeletionMixin, UserAdmin):
    """The account admin of the PLATFORM site.

    The public ``user_useraccount`` holds platform identities only: the
    operators and each store's staff, whose access is a
    ``UserTenantMembership``. The store admin's ``UserAdmin`` describes
    shoppers, and on the platform its loyalty fields, order dataset and
    loyalty action read tables that exist only in store schemas
    (``GET /admin/user/useraccount/2/change/`` answered 500 on
    production, 2026-10-15). This one shows who the identity is, which
    stores it may operate and in what role, and deletes without touching
    store-only tables.
    """

    list_display = [
        "identity",
        "store_roles",
        "is_active",
        "is_staff",
        "is_superuser",
        "last_login",
        "created_at",
    ]
    card_columns = ("identity", "store_roles", "is_active", "last_login")
    list_filter = [
        PlatformIdentityKindFilter,
        "is_active",
        "is_staff",
        "is_superuser",
    ]
    search_fields = ["email", "username", "first_name", "last_name"]
    search_help_text = _("Search by email, username or name.")
    list_select_related = []
    readonly_fields = ["id", "last_login", "created_at", "updated_at"]
    date_hierarchy = None
    # Shopper features: the public schema holds none of their tables.
    feature_gates = ()
    fieldsets = (
        (
            _("Account"),
            {
                "classes": ("tab",),
                "fields": (
                    "email",
                    "username",
                    "password",
                    "first_name",
                    "last_name",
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
            _("Activity"),
            {
                "classes": ("tab",),
                "fields": ("id", "last_login", "created_at", "updated_at"),
            },
        ),
    )
    inlines = [TenantMembershipInline]
    change_form_datasets = []
    actions_detail = []

    def get_queryset(self, request):
        # The admin base queryset, without UserAdmin's subscription and
        # address counts: shopper data, empty on the platform.
        return (
            super(UserAdmin, self)
            .get_queryset(request)
            .prefetch_related("tenant_memberships__tenant")
        )

    @display(description=_("Stores"))
    def store_roles(self, obj):
        memberships = obj.tenant_memberships.all()
        if not memberships:
            return "—"
        return format_html_join(
            ", ",
            "{} · {}{}",
            (
                (
                    membership.tenant.name,
                    membership.get_role_display(),
                    "" if membership.is_active else f" ({_('inactive')})",
                )
                for membership in memberships
            ),
        )
