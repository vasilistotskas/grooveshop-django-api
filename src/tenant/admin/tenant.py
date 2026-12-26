"""The store (``Tenant``) admin: its form, fieldsets, querysets and secrets.

Provisioning a NEW tenant (the "New Store" add form) runs the same
``tenant.provisioning`` steps as ``manage.py tenant_create`` — see
``save_related`` below — so the two entry points can never drift.

The lifecycle actions (suspend, activate, destroy, export, Stripe
provisioning) are in ``tenant.admin.tenant_actions``, the test of the
store's alert addresses in ``tenant.admin.inbox_test``.
"""

from __future__ import annotations

from collections.abc import Iterable

from django import db, forms
from django.contrib import admin, messages
from django.db import transaction
from django.utils import formats, timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django_tenants import utils as tenant_utils
from unfold.admin import TabularInline
from unfold.contrib.filters.admin import ChoicesRadioFilter
from unfold.decorators import display
from unfold.widgets import UnfoldAdminPasswordWidget

from admin.base import BaseModelAdmin
from admin.branding import store_mark_url
from admin.dashboard.alert import inbox_alerts
from admin.displays import format_dt, header_two_line
from core.utils.tenant_urls import storefront_language_choices
from emails import inboxes, setup
from google_ads_dm import client as google_ads_dm_client
from redirects import services as redirect_services
from tenant import membership as tenant_membership
from tenant import provisioning as tenant_provisioning
from tenant.admin.inbox_test import InboxTestMixin
from tenant.admin.tenant_actions import TenantActionsMixin
from tenant.admin_labels import billing_badge, plan_badge, status_badge
from tenant.ai_usage import month_tokens
from tenant.billing import billing_state
from tenant.lifecycle import (
    is_protected_tenant,
)
from tenant.models import (
    Tenant,
    TenantDomain,
)
from tenant.role_scopes import TENANT_SELF_EDITABLE_FIELDS

#: What decides the languages a store's pages are served in.
_LANGUAGE_FIELDS = frozenset({"available_locales", "default_locale"})

#: Looping redirects named in one message; an address can be 512 characters.
_NAMED_REDIRECTS = 5


class TenantDomainInline(TabularInline):
    model = TenantDomain
    extra = 1
    tab = True


def self_service_tenant(request):
    """The store a non-platform operator is administering, else None.

    Returns None for platform superusers (who are unrestricted, and
    bypass permission checks anyway) and on the public schema, so every
    caller can read a non-None result as "restrict to this one store".

    This is the object-scoping half of role-derived permissions:
    ``TenantRolePermissionBackend`` decides that a store ADMIN/OWNER may
    reach ``Tenant`` at all, and this decides that they may only reach
    THEIR row. Without it, ``change_tenant`` would be a licence to edit
    every merchant's payment credentials.
    """
    # ``request.user`` is guaranteed on any real admin request
    # (AuthenticationMiddleware), but not on a bare RequestFactory one —
    # and a missing user must not raise from inside a formfield hook.
    user = getattr(request, "user", None)
    if getattr(user, "is_superuser", False):
        return None

    return tenant_membership.get_current_tenant()


#: What a store's own team reads in the place of a platform field whose answer
#: it needs: its term and languages, and whether what it typed itself is in use
#: yet.
_STORE_ANSWERS = {
    "paid_until": "display_paid_until",
    "available_locales": "display_languages",
    "from_email_verified": "display_from_email_in_use",
    "google_ads_purchase_conversion_action_id": "display_google_ads_linked",
}


def _language_names(codes: Iterable[str]) -> str:
    names = dict(storefront_language_choices())
    return ", ".join(str(names[code]) for code in codes)


def _store_shows(field: str) -> bool:
    """Whether a store's own team sees *field* on its profile: what it may
    change, its plan, and the computed ``display_*`` rows made for it."""
    return (
        field in TENANT_SELF_EDITABLE_FIELDS
        or field == "plan"
        or field.startswith("display_")
    )


class TenantAdminForm(forms.ModelForm):
    """The store form, with a write-only AI API key.

    The key's input never shows the saved key, so a blank input keeps it.
    Clearing the provider and the model switches AI off, and the key goes
    with them.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields.get("ai_api_key")
        if field is not None and self.instance.ai_api_key:
            field.help_text = _(
                "A key is saved. Leave this blank to keep it, or enter a "
                "new key to replace it."
            )

    def clean(self):
        super().clean()
        self._refuse_an_unserved_default_language()
        cleaned = self.cleaned_data
        if (
            "ai_api_key" not in self.fields
            or "ai_api_key" in self.errors
            or cleaned.get("ai_api_key")
        ):
            return cleaned
        switched_off = not (
            cleaned.get("ai_provider") or cleaned.get("ai_model")
        )
        cleaned["ai_api_key"] = (
            "" if switched_off else self._stored_ai_api_key()
        )
        return cleaned

    def _refuse_an_unserved_default_language(self) -> None:
        """On a store's own profile, which has no field for the languages it
        is served in: the model's refusal names that field, and a form that
        lacks it answers with a server error."""
        if "available_locales" in self.fields:
            return
        served = self.instance.available_locales
        chosen = self.cleaned_data.get("default_locale")
        if chosen and served and chosen not in served:
            self.add_error(
                "default_locale",
                forms.ValidationError(
                    _(
                        "Your store is not served in this language yet. "
                        "Choose one it is served in: %(languages)s. The "
                        "platform's team adds a language."
                    )
                    % {"languages": _language_names(served)},
                    code="language_not_served",
                ),
            )

    def _stored_ai_api_key(self) -> str:
        """The key saved now, not when the form was loaded.

        ``validate_ai_profile`` compares the provider with the same row, so
        a key changed by another save since the form loaded is never kept
        under a provider it was not issued for.
        """
        if self.instance.pk is None:
            return ""
        return (
            Tenant.objects.filter(pk=self.instance.pk)
            .values_list("ai_api_key", flat=True)
            .first()
            or ""
        )


@admin.register(Tenant)
class TenantAdmin(TenantActionsMixin, InboxTestMixin, BaseModelAdmin):
    form = TenantAdminForm
    list_display = [
        "display_store",
        "display_plan",
        "display_status",
        "display_billing_state",
        "display_last_activity",
        "schema_name",
        "created_at",
    ]
    list_display_links = ["display_store"]
    list_filter = [
        ("plan", ChoicesRadioFilter),
        "is_active",
    ]
    search_fields = ["name", "slug", "owner_email"]
    # ``is_active`` changes only through the Suspend / Activate actions
    # (``tenant.lifecycle``), as on the platform API: ticking it in the
    # form skipped the media flush and left ``suspended_at`` behind, a store
    # active by one rule and suspended by another.
    readonly_fields = [
        "schema_name",
        "uuid",
        "created_at",
        "updated_at",
        "is_active",
        "suspended_at",
        "suspended_reason",
        "billing_notice_stage",
        "billing_notice_term",
        "display_ai_month_tokens",
        "display_google_ads_service_account",
        "display_google_ads_linked",
        "display_from_email_in_use",
        "display_paid_until",
        "display_languages",
    ]
    inlines = [TenantDomainInline]

    # Disable the default bulk-delete action — use our explicit
    # suspend / destroy actions instead so safety checks always run.
    actions = [
        "suspend_tenants",
        "activate_tenants",
        "destroy_tenants",
        "provision_stripe_webhook",
        "export_tenant_data_action",
    ]
    actions_detail = ["send_inbox_test"]

    @display(description=_("Store"), ordering="name", header=True)
    def display_store(self, obj):
        """Store name over its primary domain, with the store's own mark.

        ``header=True`` renders two lines plus a leading square avatar:
        the store's square mark (``admin.branding.store_mark_url``),
        otherwise its initials. On a control plane listing every
        merchant, the mark is the fastest way to identify a row. Domains
        are prefetched (``get_queryset``).
        """
        primary = next(
            (domain for domain in obj.domains.all() if domain.is_primary),
            None,
        )
        name = obj.store_name or obj.name
        return header_two_line(
            name,
            primary.domain if primary else obj.schema_name,
            image_path=store_mark_url(obj),
            squared=True,
        )

    @display(description=_("Plan"), ordering="plan")
    def display_plan(self, obj):
        return plan_badge(obj)

    @display(description=_("Status"), ordering="is_active")
    def display_status(self, obj):
        return status_badge(obj)

    @display(description=_("Billing"))
    def display_billing_state(self, obj):
        """The same classifier the Plan & Billing page renders (see
        ``tenant.billing.billing_state``) — surfaced here too so a
        past-due store is visible without leaving the Tenants list."""
        return billing_badge(billing_state(obj, timezone.localdate()))

    @admin.display(boolean=True, description=_("AI API Key"))
    def ai_api_key_is_set(self, obj):
        """Stands in for the key, which is never shown again."""
        return bool(obj.ai_api_key)

    @display(description=_("AI tokens this month"))
    def display_ai_month_tokens(self, obj):
        """What the store's AI key spent this calendar month, the figure
        ``ai_monthly_token_budget`` is held to (``tenant.ai_usage``)."""
        if obj is None or obj.pk is None:
            return "—"
        return f"{month_tokens(obj):n}"

    @display(description=_("Add this email as a user in Google Ads"))
    def display_google_ads_service_account(self, obj):
        """The platform's service account, which the store adds as a user
        of its Google Ads account (Admin, Access and security) so the
        server can report its purchases (``google_ads_dm``). Without that
        step Google answers 403 for every order."""
        return google_ads_dm_client.service_account_email()

    @admin.display(description=_("Paid Until"))
    def display_paid_until(self, obj):
        if obj.paid_until is None:
            return _("No end date")
        return formats.date_format(obj.paid_until, "SHORT_DATE_FORMAT")

    @admin.display(description=_("Languages of the store"))
    def display_languages(self, obj):
        return _language_names(obj.served_locales)

    @admin.display(
        boolean=True, description=_("Google Ads linked by the platform")
    )
    def display_google_ads_linked(self, obj):
        """Whether the platform has set the account and the conversion the
        store's purchases go to (``google_ads_dm.services``)."""
        return bool(
            obj.google_ads_customer_id
            and obj.google_ads_purchase_conversion_action_id
        )

    @admin.display(boolean=True, description=_("Your sender address is in use"))
    def display_from_email_in_use(self, obj):
        """``from_email`` is used only once the platform certified its
        domain."""
        return setup.has_own_sender(obj)

    @display(description=_("Last order"))
    def display_last_activity(self, obj):
        """The store's latest order, from its ``TenantStatsSnapshot``.

        Read inside the store's schema by ``refresh_stats_snapshot``
        rather than here: this column used to switch schema per row. "—"
        until the first refresh, and for the platform's own row, which
        has no orders.
        """
        snapshot = getattr(obj, "stats_snapshot", None)
        if snapshot is None or snapshot.last_order_at is None:
            return "—"
        return format_dt(snapshot.last_order_at)

    # The store's inboxes its alerts cannot reach, above the tabs, next to
    # the settings that name them (``render_change_form``).
    change_form_before_template = "admin/tenant/inbox_alerts.html"

    def render_change_form(
        self, request, context, add=False, change=False, form_url="", obj=None
    ):
        """On the store's own admin, warn about each of its inboxes on the
        suppression list. The rows are in the store's schema, so the
        platform's page of a store, served from ``public``, has none."""
        bound = tenant_membership.bound_tenant()
        if obj is not None and bound is not None and bound.pk == obj.pk:
            context["inbox_alerts"] = inbox_alerts(inboxes.suppressed(obj))
        return super().render_change_form(
            request, context, add, change, form_url, obj
        )

    def get_queryset(self, request):
        """A store operator sees only their own row."""
        qs = (
            super()
            .get_queryset(request)
            .select_related("stats_snapshot")
            .prefetch_related("domains")
        )
        scope = self_service_tenant(request)
        if scope is None:
            return qs
        return qs.filter(pk=scope.pk)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "ai_api_key":
            kwargs["widget"] = UnfoldAdminPasswordWidget(
                attrs={"autocomplete": "new-password"}
            )
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        """Everything except the merchant's own settings.

        An ALLOWLIST (``TENANT_SELF_EDITABLE_FIELDS``), so a field added
        to ``Tenant`` later is read-only until someone decides it is the
        merchant's to change. A denylist would silently expose it.
        """
        readonly = super().get_readonly_fields(request, obj)
        if self_service_tenant(request) is None:
            return readonly

        model_fields = {field.name for field in self.model._meta.fields}
        return (
            *(
                name
                for name in model_fields
                if name not in TENANT_SELF_EDITABLE_FIELDS
            ),
            # Computed columns (``display_*``) are never editable.
            *(name for name in readonly if name not in model_fields),
        )

    def get_fieldsets(self, request, obj=None):
        """The fields the viewer can use, tab by tab.

        A store's own team is shown what it can change
        (``TENANT_SELF_EDITABLE_FIELDS``) and the figures and addresses it
        needs for it (``display_*``), never the platform's fields: a tab
        left with none goes too, so its profile opens on the store's
        identity. The platform sees every field.

        The write-only AI key shows as "set / not set" to anyone who can
        only view the store: a read-only field is rendered decrypted.
        """
        own_store = self_service_tenant(request) is not None
        view_only = obj is not None and not self.has_change_permission(
            request, obj
        )
        # Nothing to show, hence no row, while the platform has no usable
        # credential configuration.
        hidden = (
            set()
            if google_ads_dm_client.service_account_email()
            else {"display_google_ads_service_account"}
        )
        fieldsets = []
        for name, options in super().get_fieldsets(request, obj):
            fields = options["fields"]
            if own_store:
                fields = [_STORE_ANSWERS.get(field, field) for field in fields]
            fields = [
                "ai_api_key_is_set"
                if field == "ai_api_key" and view_only
                else field
                for field in fields
                if field not in hidden
                and (not own_store or _store_shows(field))
            ]
            if fields:
                fieldsets.append((name, {**options, "fields": fields}))
        return fieldsets

    def has_add_permission(self, request):
        """Only the platform creates stores."""
        if self_service_tenant(request) is not None:
            return False
        return super().has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        """Only the platform destroys stores — and never protected ones.

        ``Tenant.delete()`` raises ``ValidationError`` for protected
        schemas, but the admin delete view does not catch it (only
        ``ProtectedError``), so the red delete button on a protected
        store was a 500 waiting behind a confirm page. Withhold
        the permission instead: the button disappears and the delete
        view answers 403, mirroring how the bulk actions skip these
        schemas.
        """
        if self_service_tenant(request) is not None:
            return False
        if obj is not None and is_protected_tenant(obj):
            return False
        return super().has_delete_permission(request, obj)

    def get_inlines(self, request, obj):
        """Domains are platform-controlled — they steer routing and TLS."""
        if self_service_tenant(request) is not None:
            return []
        return super().get_inlines(request, obj)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change and not _LANGUAGE_FIELDS.isdisjoint(form.changed_data):
            self._warn_of_looping_redirects(request, obj)

    def _warn_of_looping_redirects(self, request, tenant) -> None:
        """Name the store's redirects that loop in its new languages.

        A warning, not a refusal: the platform changes the languages on its
        own host, where the store's redirects cannot be edited."""
        schema = tenant.schema_name
        if (
            schema == tenant_utils.get_public_schema_name()
            or not tenant_utils.schema_exists(schema)
        ):
            return
        with tenant_utils.tenant_context(tenant):
            looping = redirect_services.looping_redirects()
        if not looping:
            return
        named = ", ".join(looping[:_NAMED_REDIRECTS])
        if len(looping) > _NAMED_REDIRECTS:
            named += ", …"
        self.message_user(
            request,
            ngettext(
                "In the store's new languages %(count)d redirect sends "
                "visitors round in a loop: %(redirects)s. Change it or "
                "switch it off in the store's admin, under Content, "
                "Redirects.",
                "In the store's new languages %(count)d redirects send "
                "visitors round in a loop: %(redirects)s. Change them or "
                "switch them off in the store's admin, under Content, "
                "Redirects.",
                len(looping),
            )
            % {"count": len(looping), "redirects": named},
            level=messages.WARNING,
        )

    def save_related(self, request, form, formsets, change):
        """Provision a brand-new tenant the same way ``tenant_create`` does.

        The stock Unfold "add" form only creates the ``Tenant`` row (and,
        via ``TenantMixin.save()``, the Postgres schema). Everything a
        store actually needs to be usable — the ``api.<domain>``
        TenantDomain, the owner's OWNER membership, and the tenant's
        default data — used to only happen on the CLI path
        (``manage.py tenant_create``), so a store created here left its
        owner locked out and realtime/social-login 404ing. See
        ``tenant.provisioning`` for the shared steps.

        Runs in ``save_related`` (not ``save_model``) so the
        ``TenantDomainInline`` primary domain is already persisted —
        ``ensure_api_domain`` needs it to derive the API host. Deferred
        to ``transaction.on_commit`` so a Meilisearch/page_config hiccup
        can never roll back the tenant row itself, and so the
        provisioning queries (some of which switch into the new
        tenant's own schema) only run once the row + inline domains are
        durably committed.

        Guarded to ADD only — editing an existing tenant must never
        re-derive its API domain or re-grant OWNER membership.
        """
        super().save_related(request, form, formsets, change)
        if change:
            return

        tenant_pk = form.instance.pk
        transaction.on_commit(
            lambda: self._provision_new_tenant(request, tenant_pk)
        )

    def _provision_new_tenant(self, request, tenant_pk) -> None:
        try:
            tenant = Tenant.objects.get(pk=tenant_pk)
        except Tenant.DoesNotExist:  # pragma: no cover - defensive
            return

        try:
            result = tenant_provisioning.provision_tenant(tenant)
        except Exception as exc:
            self.message_user(
                request,
                _(
                    "Tenant created, but automatic provisioning failed: "
                    "%(error)s. Provision the API domain, owner "
                    "membership, and defaults manually."
                )
                % {"error": str(exc)},
                level=messages.ERROR,
            )
            return

        parts = []
        if result["api_domain"] is not None:
            parts.append(
                _("API domain %(domain)s created.")
                % {"domain": result["api_domain"]}
            )
        else:
            self.message_user(
                request,
                _(
                    "No primary domain was set — could not derive the "
                    "API domain (api.<domain>). Add a primary domain, "
                    "then add the api.<domain> row manually: without "
                    "it, WebSocket notifications and social login will "
                    "fail."
                ),
                level=messages.WARNING,
            )

        if result["seeding_failures"]:
            self.message_user(
                request,
                _(
                    "The store was created but these defaults did not "
                    "seed: %(steps)s. It is usable, but check the server "
                    "log — a missing Meilisearch index makes EVERY search "
                    "on this store return an error until the nightly sync "
                    "repairs it."
                )
                % {"steps": ", ".join(result["seeding_failures"])},
                level=messages.WARNING,
            )

        membership_result = result["membership"]
        if membership_result is None:
            self.message_user(
                request,
                _(
                    "No UserAccount exists yet for owner %(email)s — "
                    "OWNER membership was skipped. Grant it manually "
                    "once the owner has registered."
                )
                % {"email": tenant.owner_email},
                level=messages.WARNING,
            )
        else:
            _membership, created = membership_result
            parts.append(
                _("OWNER membership %(verb)s for %(email)s.")
                % {
                    "verb": _("granted") if created else _("updated"),
                    "email": tenant.owner_email,
                }
            )

        if parts:
            self.message_user(
                request,
                " ".join(str(part) for part in parts),
                level=messages.INFO,
            )

    # Tabs, not collapsed sections: Unfold gives every tabbed fieldset its own
    # tab, and the tab bar does not wrap, so keep them few.
    fieldsets = [
        (
            _("Store"),
            {
                "classes": ["tab"],
                "fields": [
                    "name",
                    "slug",
                    "schema_name",
                    "owner_email",
                    "is_active",
                    # Here rather than under Features on purpose: it
                    # gates no storefront behaviour, it declares what
                    # KIND of tenant this row is.
                    "is_demo",
                    "is_protected",
                    "is_platform_storefront",
                    # What the store sells — selects the recommendation
                    # preset it starts from.
                    "vertical",
                    "suspended_at",
                    "suspended_reason",
                    "uuid",
                    "created_at",
                    "updated_at",
                ],
            },
        ),
        (
            _("Identity and contact"),
            {
                "classes": ["tab"],
                "fields": [
                    "store_name",
                    "store_description",
                    "store_description_i18n",
                    "contact_email",
                    "default_locale",
                    "available_locales",
                    "default_currency",
                    "logo_light_url",
                    "logo_dark_url",
                    "favicon_url",
                    "socials_discord",
                    "socials_facebook",
                    "socials_instagram",
                    "socials_linkedin",
                    "socials_pinterest",
                    "socials_reddit",
                    "socials_tiktok",
                    "socials_twitter",
                    "socials_youtube",
                ],
            },
        ),
        (
            _("Plan & Billing"),
            {
                "classes": ["tab"],
                "fields": [
                    "plan",
                    "paid_until",
                    "billing_notice_stage",
                    "billing_notice_term",
                    "stripe_connect_account_id",
                ],
            },
        ),
        (
            _("Features"),
            {
                "classes": ["tab"],
                "fields": [
                    "loyalty_enabled",
                    "blog_enabled",
                    "promotions_enabled",
                    "gift_cards_enabled",
                    # Was absent entirely, so the wholesale plan gate
                    # could only be flipped from a shell — every other
                    # plan gate is here.
                    "b2b_enabled",
                    "recommendations_enabled",
                    "agent_commerce_enabled",
                    "agent_hosted_payment_enabled",
                    "acp_bearer_token",
                ],
            },
        ),
        (
            _("Marketing"),
            {
                "classes": ["tab"],
                "fields": [
                    "seo_author",
                    "google_site_verification",
                    "bing_site_verification",
                    "pinterest_domain_verify",
                    "meta_pixel_id",
                    "tiktok_pixel_id",
                    "clarity_project_id",
                    "ga_tracking_id",
                    "ga4_api_secret",
                    "google_ads_conversion_id",
                    "google_ads_purchase_label",
                    "google_ads_add_to_cart_label",
                    "google_ads_begin_checkout_label",
                    "google_ads_add_payment_info_label",
                    "google_ads_page_view_label",
                    "google_ads_customer_id",
                    "google_ads_login_customer_id",
                    "google_ads_purchase_conversion_action_id",
                    "display_google_ads_service_account",
                    "meta_capi_access_token",
                    "indexnow_key",
                ],
            },
        ),
        (
            _("Email & Security"),
            {
                "classes": ["tab"],
                "fields": [
                    "from_email",
                    "newsletter_from_email",
                    "from_email_verified",
                    "resend_api_key",
                    "resend_webhook_secret",
                    "totp_issuer",
                    "allowed_csp_sources",
                ],
            },
        ),
        # A tab of its own, so that its explanation goes with its fields: a
        # store's own team sees neither.
        (
            "Cloudflare",
            {
                "classes": ["tab"],
                "fields": ["cloudflare_zone_id", "cloudflare_api_token"],
                "description": _(
                    "The Cloudflare fields are only for a store on its own "
                    "domain in its own Cloudflare account. Leave them empty "
                    "on a platform hostname."
                ),
            },
        ),
        (
            _("Payments"),
            {
                "classes": ["tab"],
                "fields": [
                    "viva_wallet_merchant_id",
                    "viva_wallet_api_key",
                    "viva_wallet_client_id",
                    "viva_wallet_client_secret",
                    "viva_wallet_webhook_verification_key",
                    "viva_wallet_source_code",
                    "viva_wallet_live_mode",
                    "stripe_publishable_key",
                    "stripe_secret_key",
                ],
            },
        ),
        (
            _("Shipping"),
            {
                "classes": ["tab"],
                "fields": [
                    "acs_api_key",
                    "acs_company_id",
                    "acs_company_password",
                    "acs_user_id",
                    "acs_user_password",
                    "acs_billing_code",
                    "acs_station_origin",
                    "box_now_partner_id",
                    "box_now_client_id",
                    "box_now_client_secret",
                    "box_now_warehouse_id",
                    "box_now_notify_phone",
                    "box_now_webhook_secret",
                    "box_now_live_mode",
                ],
            },
        ),
        (
            _("Invoicing & myDATA"),
            {
                "classes": ["tab"],
                "fields": [
                    "mydata_user_id",
                    "mydata_subscription_key",
                ],
            },
        ),
        (
            _("AI"),
            {
                "classes": ["tab"],
                "fields": [
                    "ai_provider",
                    "ai_model",
                    "ai_api_key",
                    "ai_reasoning_effort",
                    "ai_monthly_token_budget",
                    "display_ai_month_tokens",
                ],
                "description": _(
                    "The AI provider, model, API key and reasoning effort "
                    "used by the storefront chat assistant and "
                    "page-builder AI tools, and the monthly token budget "
                    "they are held to. Clear the provider, the model "
                    "and the reasoning effort to switch AI features off; "
                    "the saved key is removed with them. "
                    "There is no platform fallback. A saved key is never "
                    "shown again."
                ),
            },
        ),
    ]

    def has_module_permission(self, request):
        """Public always; a tenant host only for its own ADMIN/OWNER.

        This was public-only, which made "ADMIN — full admin within the
        tenant (settings, team)" unreachable: a merchant could not edit
        their own store name, branding or payment credentials. The grant
        comes from the role (``TenantRolePermissionBackend`` withholds
        it from STAFF), and ``get_queryset`` plus ``get_readonly_fields``
        confine it to their own row and their own fields.
        """
        if db.connection.schema_name == "public":
            return True
        return request.user.has_perm("tenant.change_tenant")

    def get_actions(
        self, request, action_location=admin.ActionLocation.CHANGE_LIST
    ):
        """Drop delete_selected, and platform lifecycle for merchants.

        Suspend/activate/destroy are the platform's levers; leaving them
        exposed would let a merchant suspend — or destroy — their own
        store from the store admin.
        """
        actions = super().get_actions(request, action_location=action_location)
        actions.pop("delete_selected", None)
        if self_service_tenant(request) is not None:
            for name in (
                "suspend_tenants",
                "activate_tenants",
                "destroy_tenants",
                # Whole-schema dump written to the private volume — an
                # operator offboarding step, not a merchant self-service
                # download.
                "export_tenant_data_action",
            ):
                actions.pop(name, None)
        return actions
