import logging

from allauth.usersessions.adapter import get_adapter as get_sessions_adapter
from django import db
from django.contrib import admin
from django.contrib.admin import ModelAdmin as DjangoModelAdmin
from django.contrib.admin.exceptions import NotRegistered
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django_celery_results.admin import (
    GroupResultAdmin as BaseGroupResultAdmin,
)
from django_celery_results.admin import TaskResultAdmin as BaseTaskResultAdmin
from django_celery_results.models import GroupResult, TaskResult
from django_tenants import utils as tenant_utils
from django_tenants.utils import get_public_schema_name
from unfold.admin import ModelAdmin
from unfold.contrib.filters.admin import DropdownFilter
from unfold.decorators import display

from admin.base import BaseModelAdmin
from admin.mixins import (
    IsSuperuserOnlyModelAdmin,
    StripeMirrorModelAdmin,
    WithheldOnTenantHostModelAdmin,
)
from admin.store_settings import register_setting_admin
from core.cache.models import CachePurgeLog
from core.result_backend import ran_in_store, ran_on_platform, store_of
from core.session_store import SessionStore
from tenant.models import Tenant
from user.services import logins

logger = logging.getLogger(__name__)


class EndsTheLogin(DjangoModelAdmin):
    """Deleting a row, or a selection of them, ends the login it belongs to
    (``user.services.logins``). Django's own delete would leave the session,
    which goes on without its row and is given another token. A sign-in alone
    makes a row: one added by hand would belong to no login."""

    def has_add_permission(self, request):
        return False

    def delete_model(self, request, obj):
        self.delete_queryset(
            request, self.model._default_manager.filter(pk=obj.pk)
        )


class EndsTheTokensLogin(EndsTheLogin):
    def delete_queryset(self, request, queryset):
        logins.end_logins(queryset)


class EndsTheSession(EndsTheLogin):
    @transaction.atomic
    def delete_queryset(self, request, queryset):
        # Under the keys they have once their accounts are held: a key changes
        # under that lock alone, so these are the ones to delete below too.
        sessions = logins.hold_accounts(queryset)
        get_sessions_adapter().end_sessions(sessions)
        if db.connection.schema_name != get_public_schema_name():
            return
        # The staff's rows are here; the session itself is in the schema of
        # the host whose admin they signed in to.
        for store in Tenant.objects.stores():
            with tenant_utils.schema_context(store.schema_name):
                for session in sessions:
                    SessionStore().delete(session.session_key)


#: What a third-party admin gets beside the common guards, by model.
ENDS_THE_LOGIN = {
    "knox.AuthToken": EndsTheTokensLogin,
    "usersessions.UserSession": EndsTheSession,
}


def override_third_party_admins():
    """Re-register third-party admin classes with Unfold ModelAdmin.

    Called from ``MyAdminConfig.ready()``, not at module level: after
    autodiscover has imported every app's admin module (the third-party
    classes replaced here among them), and before
    ``register_platform_models`` copies the default registry onto the
    platform site, so both sites get the classes registered here.
    """
    for model_class, admin_class in [
        (TaskResult, TaskResultAdmin),
        (GroupResult, GroupResultAdmin),
    ]:
        try:
            admin.site.unregister(model_class)
        except NotRegistered:
            pass
        admin.site.register(model_class, admin_class)
    register_setting_admin()

    for model, model_admin in dict(admin.site._registry).items():
        if model._meta.app_label not in [
            "djstripe",
            "knox",
            "socialaccount",
            "mfa",
            "account",
            "usersessions",
            "sites",
        ]:
            continue

        admin.site.unregister(model)

        # The mixins go FIRST so their permission overrides win the
        # MRO: these are third-party admins (sites.Site, ...) that never
        # reach BaseModelAdmin.
        guards = (
            (StripeMirrorModelAdmin, WithheldOnTenantHostModelAdmin)
            if model._meta.app_label == "djstripe"
            else (WithheldOnTenantHostModelAdmin,)
        )
        if ends_the_login := ENDS_THE_LOGIN.get(model._meta.label):
            guards = (*guards, ends_the_login)
        new_admin_class = type(
            f"{model.__name__}AdminOverride",
            (
                *guards,
                model_admin.__class__,
                ModelAdmin,
            ),
            {},
        )

        admin.site.register(model, new_admin_class)


class TaskResultStoreFilter(DropdownFilter):
    """Which store's task failed, from the schema ``TenantTask`` recorded.

    Task results live in one public-schema table, so this is a match on
    the stored ``meta`` (see ``core.result_backend``), not a foreign key.
    """

    title = _("Store")
    parameter_name = "store"

    #: Not a schema name: the public schema is not a store.
    PLATFORM = "platform"

    def lookups(self, request, model_admin):
        return [
            (self.PLATFORM, _("Platform")),
            *(
                (schema_name, name)
                for schema_name, name in Tenant.objects.exclude(
                    schema_name=get_public_schema_name()
                )
                .order_by("name")
                .values_list("schema_name", "name")
            ),
        ]

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return queryset
        if value == self.PLATFORM:
            return queryset.filter(ran_on_platform())
        return queryset.filter(ran_in_store(value))


class TaskResultAdmin(BaseTaskResultAdmin, BaseModelAdmin):
    """Background-task failures for every store, on the control plane only.

    ``BaseModelAdmin``'s ``WithheldOnTenantHostModelAdmin`` keeps it off a
    store's own admin (``django_celery_results`` is a shared-only app): a
    store owner never sees another store's failures.
    """

    list_display = (
        "task_id",
        "store",
        "periodic_task_name",
        "task_name",
        "date_done",
        "status",
        "worker",
    )
    list_filter = (TaskResultStoreFilter, *BaseTaskResultAdmin.list_filter)

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        changelist = (getattr(response, "context_data", None) or {}).get("cl")
        if changelist is not None:
            # One query for the names, not one per row.
            names = dict(Tenant.objects.values_list("schema_name", "name"))
            for row in changelist.result_list:
                schema_name = store_of(row)
                row.store_label = (
                    _("Platform")
                    if schema_name in (None, get_public_schema_name())
                    else names.get(schema_name, schema_name)
                )
        return response

    @display(description=_("Store"))
    def store(self, obj):
        return getattr(obj, "store_label", "—")


class GroupResultAdmin(BaseGroupResultAdmin, BaseModelAdmin):
    pass


@admin.register(CachePurgeLog)
class CachePurgeLogAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    # ``actor_email`` rather than ``actor``: this changelist is control-plane
    # only, where the cross-schema FK does resolve correctly, but showing the
    # stored string keeps one display that is right in every context and
    # survives the user row being deleted.
    list_display = (
        "created_at",
        "actor_email",
        "schema_name",
        "surface_summary",
        "total_django",
        "total_nuxt",
        "total_blocked",
        "dry_run",
    )
    date_hierarchy = "created_at"
    list_filter = ("dry_run", "schema_name", "created_at")
    search_fields = ("actor_email", "schema_name")
    readonly_fields = (
        "actor",
        "actor_email",
        "schema_name",
        "created_at",
        "surfaces",
        "dry_run",
        "total_django",
        "total_nuxt",
        "total_blocked",
        "detail",
    )

    @admin.display(description="Surfaces")
    def surface_summary(self, obj):
        codes = obj.surfaces or []
        return ", ".join(codes) if codes else "—"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
