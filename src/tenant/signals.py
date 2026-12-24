from __future__ import annotations

from corsheaders.signals import check_request_enabled
from django.conf import settings
from django.db import connection
from django.db.models import ProtectedError
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django_tenants.utils import get_public_schema_name

from country.models import Country
from region.models import Region
from tenant import celery as tenant_celery
from tenant.cache import bump_cache_generation
from tenant.credentials import (
    CARRIER_CREDENTIAL_FIELDS,
    PAYMENT_CREDENTIAL_FIELDS,
)
from tenant.enum import SuspendedReason
from tenant.features import (
    feature_plan_flags,
    feature_setting_keys,
    preference_setting_keys,
)
from tenant.lifecycle import activate_tenant
from tenant.middleware import origin_belongs_to_tenant
from tenant.models import Tenant, TenantDomain
from tenant.reference_guard import references_to
from tenant.switches import on_switch_change
lazy from cart import reminder_switch
lazy from core import tasks as core_tasks

# Every page the storefront has cached for a store shows what the store
# offers (navigation, footer, product cards), so a feature switch purges
# them all, and so does a preference switch (bottom navigation, cart,
# catalogue). The purge also drops the storefront's copy of the resolve
# payload, where both now live. The storefront reads the plan flags from
# that copy too, so a plan purge waits until the copy has expired.
on_switch_change(
    setting_keys=feature_setting_keys() | preference_setting_keys(),
    plan_flags=feature_plan_flags(),
    task="core.tasks.purge_store_pages_task",
    plan_countdown=settings.STOREFRONT_TENANT_CACHE_SECONDS,
)

# The language switcher, hreflang set and sitemap of every page follow
# ``available_locales``. The storefront reads it from its copy of the
# resolve payload, so the purge waits until that copy has expired.
on_switch_change(
    setting_keys=(),
    plan_flags=("available_locales",),
    task="core.tasks.purge_store_locales_task",
    plan_countdown=settings.STOREFRONT_TENANT_CACHE_SECONDS,
)

# A carrier's credentials decide whether it delivers at all, as its
# ``ShippingProvider`` row's switch does: the store's shipping options and
# the countries and regions it ships to follow them.
on_switch_change(
    setting_keys=(),
    plan_flags=CARRIER_CREDENTIAL_FIELDS,
    task="shipping.tasks.purge_carrier_gate_surfaces",
)

# A payment provider's credentials decide whether its ways to pay are offered.
on_switch_change(
    setting_keys=(),
    plan_flags=PAYMENT_CREDENTIAL_FIELDS,
    task="pay_way.tasks.purge_payment_gate_surfaces",
)


@receiver(check_request_enabled, dispatch_uid="tenant.allow_tenant_origin")
def allow_tenant_origin(sender, request, **kwargs) -> bool:
    """CORS allow for the CURRENT tenant's own domains.

    ``CORS_ALLOWED_ORIGINS`` holds the platform origins; every tenant
    storefront is a distinct origin that only its ``TenantDomain`` rows
    know, so the static list cannot cover them and an allow-all would
    hand credentialed CORS to the whole internet. django-cors-headers
    echoes the Origin (with credentials) when a receiver returns True.
    ``CorsMiddleware`` sits after ``TenantMainMiddleware``, so the tenant
    is bound; ``connection.tenant`` rather than ``get_current_tenant``
    so the platform console's own domain rows count on the public
    schema too. Server-to-server callers (Nuxt SSR, the agent gateway,
    media-stream) send no Origin and never reach this.
    """
    origin = request.headers.get("Origin", "")
    if not origin:
        return False
    return origin_belongs_to_tenant(getattr(connection, "tenant", None), origin)


@receiver(
    [post_save, post_delete],
    sender=TenantDomain,
    dispatch_uid="tenant.bump_generation_on_domain_change",
)
def bump_generation_on_domain_change(sender, instance, **kwargs):
    """A domain row changed: move the tenant's cached entries on.

    Both families read it — ``tenant_domains`` is the list itself, and
    the resolve payload embeds cross-row derivations
    (``apiDomain``/``assetsDomain``/``staticDomain`` prefer an explicit
    prefixed sibling row), so adding e.g. ``assets-staging.…`` changes
    what the PRIMARY domain resolves to (observed on staging
    2026-08-19). One generation covers every sibling at once.

    ``tenant_id``, not ``tenant``: on a cascade the parent row may be
    going too, and the UPDATE then simply matches nothing.
    """
    bump_cache_generation(pk=instance.tenant_id)


def _bump_generation_for_current_schema() -> None:
    """Bump the generation of the tenant whose schema this write is in.

    For rows that live in a TENANT schema and are folded into the cached
    ``TenantConfigSerializer`` payload. The public schema owns no
    storefront's settings or pay-ways, so a write there (seed and
    fixture loads) moves nothing. ``Tenant`` is a shared model: the
    tenant schema's ``search_path`` ends in ``public``, so the UPDATE
    reaches it without leaving the caller's transaction.
    """
    schema = connection.schema_name
    if schema == "public":
        return
    bump_cache_generation(schema_name=schema)


@receiver(
    post_save,
    sender="extra_settings.Setting",
    dispatch_uid="tenant.bump_generation_on_agent_setting_change",
)
def bump_generation_on_agent_setting_change(sender, instance, **kwargs):
    """Move the tenant-resolve cache on when a merchant edits a setting
    that is FOLDED into the cached TenantConfig payload.

    ``AGENT_COMMERCE_ENABLED`` / ``PRODUCT_FEEDS_ENABLED`` are combined
    with the plan flag inside ``TenantConfigSerializer``, and so is every
    feature switch in ``TenantConfig.features`` and every preference in
    ``TenantConfig.preferences`` (``src/tenant/features.py``)
    — without this bump a merchant toggle would sit behind the resolve
    cache for the full TTL. Setting rows live in the TENANT schema, so
    the current connection schema identifies whose generation to bump.
    """
    if getattr(instance, "name", "") not in {
        "AGENT_COMMERCE_ENABLED",
        "PRODUCT_FEEDS_ENABLED",
        "AGENT_HOSTED_PAYMENT_ENABLED",
        # Served as ``TenantConfig.indexnow_key`` while it is on.
        "INDEXNOW_ENABLED",
        # Served as ``TenantConfig.blog_cover_crop_position``.
        "BLOG_COVER_CROP_POSITION",
        # Folded into ``TenantConfig.preferences`` (``checkout_reminders``).
        reminder_switch.HOURS_SETTING,
        # Folded into ``TenantConfig.features`` and ``.preferences``.
        *feature_setting_keys(),
        *preference_setting_keys(),
    }:
        return
    _bump_generation_for_current_schema()


@receiver(
    [post_save, post_delete],
    sender="pay_way.PayWay",
    dispatch_uid="tenant.bump_generation_on_pay_way_change",
)
def bump_generation_on_pay_way_change(sender, instance, **kwargs):
    """Move the tenant-resolve cache on when a pay-way changes.

    ``agent_payment_instruments`` is derived from the tenant's active
    offline pay-ways inside ``TenantConfigSerializer``, so a merchant
    enabling cash-on-delivery would otherwise stay invisible to AI
    agents for the full TTL — the agent gateway reads that list to
    decide which UCP payment instruments the store advertises.
    """
    _bump_generation_for_current_schema()


@receiver(
    [post_save, post_delete],
    sender="shipping.ShippingProvider",
    dispatch_uid="tenant.bump_generation_on_shipping_provider_change",
)
def bump_generation_on_shipping_provider_change(sender, instance, **kwargs):
    """Move the tenant-resolve cache on when a carrier changes.

    ``shippingCarriers`` is the tenant's active carriers, so switching
    one on or off, or renaming it, must not sit behind the resolve cache
    for the full TTL.
    """
    _bump_generation_for_current_schema()


@receiver(
    [post_save, post_delete],
    sender="texts.TextOverride",
    dispatch_uid="tenant.bump_generation_on_text_override_change",
)
def bump_generation_on_text_override_change(sender, instance, **kwargs):
    """Move the tenant's cached entries on when a store's text changes.

    The public overrides read (``texts.views``) is keyed by the
    generation, so a saved, reset or restored text is served at once
    instead of after its TTL.
    """
    _bump_generation_for_current_schema()


@receiver(
    [post_save, post_delete],
    sender="redirects.Redirect",
    dispatch_uid="tenant.bump_generation_on_redirect_change",
)
def bump_generation_on_redirect_change(sender, instance, **kwargs):
    """Move the tenant's cached entries on when a redirect changes: the
    public redirect map (``redirects.views``) is keyed by the generation."""
    _bump_generation_for_current_schema()


@receiver(
    post_save,
    sender="builder.BuilderRelease",
    dispatch_uid="tenant.bump_generation_on_builder_release",
)
def bump_generation_on_builder_release(sender, instance, **kwargs):
    """Move the tenant's cached entries on when a release is published or
    rolled back.

    The public read of the current release (``builder.published``) keeps
    the current release number under the generation, so a new release is
    served at once. A release is immutable and never deleted, so only a
    save counts. The bump rides the release's own transaction.
    """
    _bump_generation_for_current_schema()


@receiver(
    [post_save, post_delete],
    sender="emails.EmailSwitch",
    dispatch_uid="tenant.bump_generation_on_email_switch_change",
)
def bump_generation_on_email_switch_change(sender, instance, **kwargs):
    """Move the tenant's cached entries on when a store switches an email
    type on or off, so the send path (``emails.send.switched_off_keys``,
    cached per generation) follows at once instead of after its TTL.

    The checkout reminder's switch is part of the tenant payload too
    (``preferences.checkout_reminders``), so it purges the storefront's
    copy as a preference switch does. A setting needs no such step: saving
    any purges the ``settings`` surface, which drops that copy."""
    _bump_generation_for_current_schema()
    if (
        instance.type_key == reminder_switch.REMINDER_EMAIL
        and connection.schema_name != get_public_schema_name()
    ):
        tenant_celery.dispatch_on_commit(core_tasks.purge_store_pages_task)


@receiver(post_save, sender=Tenant, dispatch_uid="tenant.reactivate_on_renewal")
def reactivate_on_renewal(sender, instance, **kwargs):
    """Recording a payment lifts a BILLING suspension immediately.

    An operator who moves ``paid_until`` to today or later on a store
    the dunning task suspended should not have to remember a second
    step. Scoped strictly to ``suspended_reason == BILLING`` — a manual
    (abuse/legal) suspension is never lifted by bookkeeping.

    Recursion-safe: ``activate_tenant`` saves the row, which re-enters
    this receiver with ``is_active=True`` and exits on the first guard.
    The dunning task's own suspension save also lands here, but at that
    moment ``paid_until`` is necessarily in the past, so nothing fires.
    """
    if instance.is_active:
        return
    if instance.suspended_reason != SuspendedReason.BILLING:
        return
    if instance.paid_until is None:
        return
    if instance.paid_until < timezone.localdate():
        return
    activate_tenant(instance)


@receiver(
    pre_delete,
    sender=Country,
    dispatch_uid="tenant.refuse_delete_country_in_use",
)
@receiver(
    pre_delete,
    sender=Region,
    dispatch_uid="tenant.refuse_delete_region_in_use",
)
def refuse_delete_of_reference_data_in_use(sender, instance, **kwargs):
    """Never delete a country or region a store's rows still point at.

    The admin refuses first, on its confirmation page, naming the stores
    (``tenant.deletion.PublicReferenceDataDeletionMixin``). This is the
    backstop for every other path - the shell, a management command, a
    delete issued from inside one store's schema, which would null that
    store's orders and addresses while another store's rows still
    reference the row.

    Raises inside ``Collector.delete``'s transaction, so nothing is
    removed.
    """
    in_use = references_to([instance])
    if in_use:
        raise ProtectedError(
            "{} is still used: {}".format(
                instance, "; ".join(str(refs) for refs in in_use)
            ),
            set(),
        )
