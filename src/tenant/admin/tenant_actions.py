"""The store admin's lifecycle actions.

Lifecycle model
---------------
ACTIVE  --[suspend_tenants]--> SUSPENDED  --[activate_tenants]--> ACTIVE
SUSPENDED (>24 h) --[destroy_tenants]--> DELETED

Safety invariants:
- Protected tenants (``is_protected_tenant``: the public schema, or a
  row with ``Tenant.is_protected`` set) are skipped by suspend, activate
  and destroy, with a warning message.
- Destroy requires the tenant to be suspended (``is_active=False``)
  AND ``suspended_at`` to be at least 24 hours in the past. This
  prevents fat-finger destruction immediately after suspension.
- Destroy requires an explicit second confirmation (intermediate page)
  before it calls ``tenant.delete(force_drop=True)``, which drops the
  Postgres schema and then removes the row. This is irreversible.
- The default Django ``delete_selected`` bulk action is disabled
  (``TenantAdmin.get_actions``) so operators cannot bypass our safety
  rails via the standard delete path.

Lifecycle actions also write ``LogEntry``/``HistoricalRecords`` rows
(``self.log_change``/``self.log_deletions``) so Unfold's History tab and
``Tenant.history`` are meaningful audit trails, not just current state.

The actions stay methods, on a mixin: Unfold finds each by name on the
admin instance and checks the ``has_<permission>_permission`` methods
the decorator declares (``TenantAdmin`` has them).
"""

from __future__ import annotations

from django import urls
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from unfold.decorators import action
from unfold.enums import ActionVariant

from tenant import provisioning as tenant_provisioning
from tenant.enum import SuspendedReason
from tenant.lifecycle import (
    SUSPEND_COOLDOWN,
    activate_tenant,
    destroy_refusal,
    destroy_tenant,
    export_tenant_data,
    is_protected_tenant,
    suspend_tenant,
)
from tenant.models import (
    Tenant,
)


class TenantActionsMixin(admin.ModelAdmin):
    """The store admin's lifecycle actions and what they render."""

    # Action — Provision Stripe
    # ------------------------------------------------------------------

    @action(
        description=_("Provision Stripe webhook"),
        permissions=["change"],
        icon="webhook",
    )
    def provision_stripe_webhook(self, request, queryset):
        """Register the tenant's Stripe API key + webhook endpoint.

        Deliberately NOT stripped for merchants in ``get_actions``:
        pasting a Stripe secret into the Tenant form is exactly the
        moment this needs to run, and until now the only way to run it
        was ``manage.py bootstrap_stripe`` — so a merchant who saved
        their key got no webhook endpoint, dj-stripe never received
        ``payment_intent.succeeded``, and their Stripe orders never
        confirmed, with nothing in the product surfacing why.

        Safe for a merchant to trigger on their own store: the queryset
        is already scoped to their own row, and it only ever touches
        THEIR Stripe account using THEIR key. Idempotent — an existing
        endpoint is reported, not replaced (rotation stays a CLI
        operation, since it needs the old endpoint disabled in the
        Stripe dashboard first).
        """
        level_by_status = {
            "created": messages.SUCCESS,
            "exists": messages.INFO,
            "no_key": messages.WARNING,
            "no_domain": messages.ERROR,
        }

        for tenant in queryset:
            if is_protected_tenant(tenant):
                continue
            try:
                result = tenant_provisioning.provision_stripe(tenant)
            except Exception as exc:
                self.message_user(
                    request,
                    _("%(store)s: Stripe provisioning failed — %(error)s")
                    % {"store": tenant.name, "error": exc},
                    messages.ERROR,
                )
                continue

            self.message_user(
                request,
                f"{tenant.name}: {result['detail']}",
                level_by_status.get(result["status"], messages.INFO),
            )
            if result["status"] == "created":
                self.log_change(
                    request, tenant, str(_("Provisioned Stripe webhook"))
                )

    # ------------------------------------------------------------------
    # Action — Export store data (GDPR art. 28(3)(g) "return")
    # ------------------------------------------------------------------

    @action(
        description=_("Export store data (before destroying)"),
        permissions=["change"],
        icon="download",
    )
    def export_tenant_data_action(self, request, queryset):
        """Give the controller the "return" half of their art. 28 choice.

        A processor must delete OR RETURN personal data at the end of
        processing, AT THE CONTROLLER'S CHOICE. Destroying a store used
        to offer only deletion, which answers half the article and takes
        the merchant's own records with it.

        Platform-operator only: the queryset spans stores, and the dump
        is written to the private volume rather than handed to a
        browser, so it is an operator step in the offboarding runbook
        rather than a self-service download.
        """
        for tenant in queryset:
            if is_protected_tenant(tenant):
                continue
            try:
                path = export_tenant_data(
                    tenant, actor=getattr(request.user, "email", "") or ""
                )
            except Exception as exc:
                self.message_user(
                    request,
                    _("%(store)s: export failed — %(error)s")
                    % {"store": tenant.name, "error": exc},
                    messages.ERROR,
                )
                continue
            self.message_user(
                request,
                _("%(store)s: data exported to %(path)s")
                % {"store": tenant.name, "path": path},
                messages.SUCCESS,
            )

    # ------------------------------------------------------------------
    # Action A — Suspend
    # ------------------------------------------------------------------

    @action(
        description=_("Suspend selected tenants"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="pause_circle",
    )
    def suspend_tenants(self, request, queryset):
        """Set ``is_active=False`` and stamp ``suspended_at``.

        Reversible via ``activate_tenants``. Does not touch the
        Postgres schema or any data. Skips protected schemas.

        Semantics (first-suspension stamping, cooldown preservation)
        live in ``tenant.lifecycle.suspend_tenant`` — the same code
        path the billing dunning task uses, with a different reason.
        """
        skipped = []
        suspended = []

        for tenant in queryset:
            if is_protected_tenant(tenant):
                skipped.append(tenant.name)
                continue
            if suspend_tenant(tenant, reason=SuspendedReason.MANUAL):
                suspended.append(tenant.name)
                self.log_change(
                    request, tenant, str(_("Suspended via platform admin"))
                )

        if skipped:
            self.message_user(
                request,
                _("Skipped protected tenants: %(names)s")
                % {"names": ", ".join(skipped)},
                level=messages.WARNING,
            )
        if suspended:
            self.message_user(
                request,
                _("Suspended %(count)d tenant(s): %(names)s")
                % {"count": len(suspended), "names": ", ".join(suspended)},
            )

    # ------------------------------------------------------------------
    # Action — Activate (reverse of suspend)
    # ------------------------------------------------------------------

    @action(
        description=_("Activate selected tenants"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="play_circle",
    )
    def activate_tenants(self, request, queryset):
        """Re-activate a suspended tenant. Clears ``suspended_at`` and
        ``suspended_reason`` (via ``tenant.lifecycle.activate_tenant``).

        Skips protected schemas.
        """
        skipped = []
        activated = []

        for tenant in queryset:
            if is_protected_tenant(tenant):
                skipped.append(tenant.name)
                continue
            if activate_tenant(tenant):
                activated.append(tenant.name)
                self.log_change(
                    request, tenant, str(_("Activated via platform admin"))
                )

        if skipped:
            self.message_user(
                request,
                _("Skipped protected tenants: %(names)s")
                % {"names": ", ".join(skipped)},
                level=messages.WARNING,
            )
        if activated:
            self.message_user(
                request,
                _("Activated %(count)d tenant(s): %(names)s")
                % {"count": len(activated), "names": ", ".join(activated)},
            )

    # ------------------------------------------------------------------
    # Action B — Permanently destroy
    # ------------------------------------------------------------------

    @action(
        description=_("Permanently destroy tenant + drop schema"),
        permissions=["delete"],
        variant=ActionVariant.DANGER,
        icon="delete_forever",
    )
    def destroy_tenants(self, request, queryset):
        """Drop the Postgres schema and remove the Tenant row.

        Safety gates (all must pass for a tenant to be destroyed):

        0. The operator has explicitly confirmed on an intermediate
           page (see ``_destroy_confirmation_page``) — a second,
           deliberate click, not just the one that opened the bulk
           action dropdown.
        1. The tenant is not protected (``is_protected_tenant``).
        2. Tenant is suspended (``is_active=False``).
        3. ``suspended_at`` is at least ``SUSPEND_COOLDOWN`` in the past —
           prevents accidental destruction immediately after suspension.

        Gates 1-3 are ``tenant.lifecycle.destroy_refusal``; they are
        evaluated here only to bucket the operator messages, and
        ``destroy_tenant`` enforces them again itself.

        This action is **irreversible**. The Postgres schema and all
        tenant data are permanently gone after this runs.
        """
        if request.POST.get("destroy_confirmed") != "yes":
            return self._destroy_confirmation_page(request, queryset)

        now = timezone.now()
        skipped_protected = []
        skipped_not_suspended = []
        skipped_cooldown = []
        destroyed = []

        for tenant in queryset:
            refusal = destroy_refusal(tenant, now=now)
            if refusal == "protected":
                skipped_protected.append(tenant.name)
                continue
            if refusal == "not_suspended":
                skipped_not_suspended.append(tenant.name)
                continue
            if refusal == "cooldown":
                remaining = SUSPEND_COOLDOWN - (now - tenant.suspended_at)
                remaining_minutes = int(remaining.total_seconds() // 60)
                skipped_cooldown.append(
                    _("%(name)s (%(minutes)s min remaining)")
                    % {"name": tenant.name, "minutes": remaining_minutes}
                )
                continue

            # All gates passed — drop schema + row.
            try:
                # BEFORE delete(): Django 6.0 replaced the old singular
                # ``log_deletion(request, obj, object_repr)`` with a
                # queryset-based ``log_deletions(request, queryset)``
                # (its own docstring: "must be called before the
                # deletion") — the type stub declares ``queryset`` as
                # an actual ``QuerySet``, so re-query by pk rather than
                # pass ``[tenant]`` (which works at runtime — the base
                # implementation just iterates — but fails ``ty``).
                self.log_deletions(request, Tenant.objects.filter(pk=tenant.pk))
                # ONE destroy path for the admin and the platform API —
                # see tenant.lifecycle.destroy_tenant. It erases the
                # schema, files and search indexes, RETAINS invoices
                # under their statutory period, and records the erasure
                # in TenantArchive.
                result = destroy_tenant(
                    tenant, actor=getattr(request.user, "email", "") or ""
                )
                destroyed.append(tenant.name)
                if result["retention_until"]:
                    self.message_user(
                        request,
                        _(
                            "%(name)s: invoices retained until "
                            "%(until)s under the statutory record-keeping "
                            "obligation; everything else erased."
                        )
                        % {
                            "name": tenant.name,
                            "until": result["retention_until"],
                        },
                        level=messages.INFO,
                    )
            except Exception as exc:
                self.message_user(
                    request,
                    _("Error destroying %(name)s: %(error)s")
                    % {"name": tenant.name, "error": str(exc)},
                    level=messages.ERROR,
                )

        if skipped_protected:
            self.message_user(
                request,
                _("Skipped protected tenants (cannot destroy): %(names)s")
                % {"names": ", ".join(skipped_protected)},
                level=messages.WARNING,
            )
        if skipped_not_suspended:
            self.message_user(
                request,
                _("Skipped non-suspended tenants (suspend first): %(names)s")
                % {"names": ", ".join(skipped_not_suspended)},
                level=messages.WARNING,
            )
        if skipped_cooldown:
            self.message_user(
                request,
                _("Skipped tenants still within 24-hour cooldown: %(names)s")
                % {"names": ", ".join(skipped_cooldown)},
                level=messages.WARNING,
            )
        if destroyed:
            self.message_user(
                request,
                _("Permanently destroyed %(count)d tenant(s): %(names)s")
                % {"count": len(destroyed), "names": ", ".join(destroyed)},
                level=messages.SUCCESS,
            )

    def _destroy_confirmation_page(self, request, queryset):
        """An explicit, second "are you sure" step before the drop.

        Rendering an intermediate page from a bulk admin action instead
        of acting immediately is the documented Django extension point
        for two-step confirmations — the same mechanism the built-in
        ``delete_selected`` action uses, and the same shape this
        project already uses for ``ProductAdmin.apply_custom_discount``.
        The page re-POSTs the SAME action with ``destroy_confirmed=yes``,
        so nothing short of that second, deliberate click can drop a
        schema. The cooldown/protected-schema gates in
        ``destroy_tenants`` still run in full on that second POST — this
        only adds a step before them, it does not replace them.

        The changelist URL is resolved against
        ``self.admin_site.name`` rather than hardcoded in the template:
        this action is platform-only (``get_actions`` strips it for
        merchants), reached exclusively through ``PlatformAdminSite``
        (namespace ``platform_admin``), not the merchant ``admin`` site.
        """
        opts = self.model._meta
        site_name = self.admin_site.name
        context = {
            **self.admin_site.each_context(request),
            "title": _("Are you sure?"),
            "queryset": queryset,
            "opts": opts,
            "action_checkbox_name": ACTION_CHECKBOX_NAME,
            "changelist_url": urls.reverse(
                f"{site_name}:{opts.app_label}_{opts.model_name}_changelist"
            ),
        }
        return render(
            request, "admin/tenant/destroy_confirmation.html", context
        )
