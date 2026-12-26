"""The store team admin: who belongs to a store, and in which role."""

from __future__ import annotations

import dataclasses
from functools import wraps
from typing import Any

from django import db, forms
from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from django_tenants import utils as tenant_utils

from admin.base import BaseModelAdmin
from tenant import membership as tenant_membership
from tenant.admin.tenant import self_service_tenant
from tenant.enum import TenantMembershipRole
from tenant.membership import bound_tenant
from tenant.models import (
    Tenant,
    UserTenantMembership,
)
from tenant.role_scopes import selectable_roles
from user.models.account import UserAccount


def _public_schema_context():
    return tenant_utils.schema_context(tenant_utils.get_public_schema_name())


class StoreTeamMemberForm(forms.ModelForm):
    """Add a person to the store's own team, by their exact email.

    Staff identities are shared across every store (they live in the
    public schema), so a chooser of "all accounts" would show a store's
    Admin every other store's people and the platform's operators. The
    person has to be named instead: the address must match one existing
    platform account exactly. Nothing is listed, searched by prefix, or
    suggested, and the store is never a field: it is always this one.
    """

    email = forms.EmailField(
        label=_("Email address"),
        help_text=_(
            "The exact email address of the person's existing platform account."
        ),
    )

    class Meta:
        model = UserTenantMembership
        fields = ("role", "is_active")

    def clean(self):
        super().clean()
        cleaned = self.cleaned_data
        email = cleaned.get("email")
        store = bound_tenant()
        if not email or store is None:
            return cleaned

        with _public_schema_context():
            matches = list(
                UserAccount.objects.filter(email__same_mailbox=email)[:2]
            )
            member = matches[0] if len(matches) == 1 else None
            already = (
                member is not None
                and UserTenantMembership.objects.filter(
                    user=member, tenant=store
                ).exists()
            )
        if member is None:
            self.add_error(
                "email",
                ValidationError(
                    _("No platform account uses this email address."),
                    code="unknown_email",
                ),
            )
        elif already:
            self.add_error(
                "email",
                ValidationError(
                    _("This person is already on the team."),
                    code="already_member",
                ),
            )
        else:
            self.instance.user = member
            self.instance.tenant = store
        return cleaned


@admin.register(UserTenantMembership)
class UserTenantMembershipAdmin(BaseModelAdmin):
    list_display = ["member", "tenant", "role", "is_active", "created_at"]
    list_filter = ["role", "is_active", "tenant"]
    search_fields = ["user__email", "user__username", "tenant__name"]
    autocomplete_fields = ["user", "tenant"]
    readonly_fields = ["created_at", "updated_at"]

    @admin.display(description=_("Member"))
    def member(self, obj):
        return obj.member

    def get_changelist(self, request, **kwargs):
        """A page of members is read from the public schema in one query."""
        changelist: Any = super().get_changelist(request, **kwargs)

        class MemberChangeList(changelist):
            def get_results(self, request):
                super().get_results(request)
                UserTenantMembership.load_members(self.result_list)

        return MemberChangeList

    def get_list_display(self, request):
        """A store's own team is all one store: no Store column."""
        columns = super().get_list_display(request)
        if self_service_tenant(request) is None:
            return columns
        return [column for column in columns if column != "tenant"]

    def get_list_filter(self, request):
        """The Store filter lists every store on the platform."""
        filters = super().get_list_filter(request)
        if self_service_tenant(request) is None:
            return filters
        return [entry for entry in filters if entry[0] != "tenant"]

    def get_search_fields(self, request):
        """Search joins the user table, which a store host resolves to
        that store's shoppers and not to the team's staff identities."""
        if self_service_tenant(request) is not None:
            return []
        return super().get_search_fields(request)

    def get_fields(self, request, obj=None):
        """A store role adds a person by email and never picks a store."""
        if self_service_tenant(request) is None:
            return super().get_fields(request, obj)
        if obj is None:
            return ["email", "role", "is_active"]
        return ["member", "role", "is_active"]

    def get_readonly_fields(self, request, obj=None):
        readonly = super().get_readonly_fields(request, obj)
        if self_service_tenant(request) is not None and obj is not None:
            return (*readonly, "member")
        return readonly

    def get_form(self, request, obj=None, change=False, **kwargs):
        if self_service_tenant(request) is not None and obj is None:
            kwargs["form"] = StoreTeamMemberForm
        return super().get_form(request, obj, change=change, **kwargs)

    def get_actions(
        self, request, action_location=admin.ActionLocation.CHANGE_LIST
    ):
        """Bulk delete keeps the store's last owner (a message, not a 500)."""
        actions = super().get_actions(request, action_location=action_location)
        delete = actions.get("delete_selected")
        if delete is not None:
            actions["delete_selected"] = dataclasses.replace(
                delete, func=_delete_selected_keeping_an_owner
            )
        return actions

    def has_module_permission(self, request):
        """Public always; a tenant host only for its own ADMIN/OWNER.

        This used to be public-only, which made "ADMIN — full admin
        within the tenant (settings, team)" unimplementable: a store
        owner could not add or remove their own staff. The grant now
        comes from the role (``TenantRolePermissionBackend`` withholds
        it from STAFF), and ``get_queryset`` confines it to that store's
        own rows.
        """
        if db.connection.schema_name == "public":
            return True
        return request.user.has_perm("tenant.view_usertenantmembership")

    def lock_first(self, request, pk) -> None:
        """A write that takes an owner away locks the store, to see that one
        remains, and then the membership."""
        list(
            Tenant.objects.select_for_update()
            .filter(user_memberships__pk=pk)
            .values_list("pk", flat=True)
        )

    def get_queryset(self, request):
        """A store operator sees only their own store's team."""
        qs = super().get_queryset(request)
        scope = self_service_tenant(request)
        if scope is None:
            return qs
        return qs.filter(tenant=scope)

    def has_change_permission(self, request, obj=None):
        """Only an OWNER may edit an OWNER row.

        "OWNER — same as ADMIN plus cannot be demoted/removed by other
        admins" (TenantMembershipRole). Without this an ADMIN could
        demote the owner and take the store.
        """
        if not super().has_change_permission(request, obj):
            return False
        return self._may_act_on(request, obj)

    def has_delete_permission(self, request, obj=None):
        if not super().has_delete_permission(request, obj):
            return False
        if obj is not None and obj.is_last_active_owner:
            return False
        return self._may_act_on(request, obj)

    def _may_act_on(self, request, obj) -> bool:
        scope = self_service_tenant(request)
        if scope is None or obj is None:
            return True
        if obj.role != TenantMembershipRole.OWNER:
            return True

        membership = tenant_membership.get_membership(request.user, scope)
        return (
            membership is not None
            and membership.role == TenantMembershipRole.OWNER
        )

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        """The role is chosen, and an ADMIN cannot mint an OWNER."""
        if db_field.name == "role":
            scope = self_service_tenant(request)
            is_owner = False
            if scope is not None:
                membership = tenant_membership.get_membership(
                    request.user, scope
                )
                is_owner = (
                    membership is not None
                    and membership.role == TenantMembershipRole.OWNER
                )
            kwargs["choices"] = selectable_roles(
                may_grant_owner=scope is None or is_owner
            )
        return super().formfield_for_choice_field(db_field, request, **kwargs)


@wraps(delete_selected)
def _delete_selected_keeping_an_owner(modeladmin, request, queryset):
    """Django's bulk delete, answering a refusal with a message.

    ``has_delete_permission`` covers one row at a time; selecting every
    owner of a store at once is only caught when the delete runs.
    """
    try:
        return delete_selected(modeladmin, request, queryset)
    except ValidationError as exc:
        modeladmin.message_user(request, " ".join(exc.messages), messages.ERROR)
        return None
