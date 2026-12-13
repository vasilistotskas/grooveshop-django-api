"""Demo-store dataset for non-production tenants.

``manage.py seed_demo_store --schema <schema>`` applies this: the data
every feature the platform ships needs in order to be *visible*. It exists
because ``grooveshop-infrastructure/scripts/staging-refresh.sh`` DROPS the
staging database and restores prod over it — anything created by hand in the
admin is gone on the next refresh, so demo data has to be code.

Scope and non-scope
-------------------
Everything here is content and configuration a merchant could enter
themselves. Nothing here supplies a third-party credential (ACS,
BoxNow, Meta, chat, OAuth): those are per-environment secrets and stay
out of version control.

Idempotent throughout — ``get_or_create``/``update_or_create`` keyed on
a natural key, so a second run is a no-op and a partial run resumes (the
one exception is the ``seed_demo_account`` step, below). Rows this module
owns are marked with the ``DEMO_MARKER`` prefix on their natural key
wherever the model has a free-text key, so a human reading the admin can
tell seeded demo rows from prod-cloned ones.

Deliberately NOT importing ``factory_boy``: it is a dev-only
dependency and is absent from the deployed image (verified — the
staging backend cannot ``import factory``). The Greek content is
hand-authored for the same reason the storefront only enables ``el``:
faker's English strings would make the demo store unreadable.

The package
-----------
``content`` holds the data, ``common`` the helpers every step shares,
``catalogue`` seeds what the store sells, ``pages`` its pages, ``purge``
evicts the caches, and this module the store's own settings, locales,
branding, newsletter topic, carrier, pay ways and demo account, plus the
ACP token. Every seeding step is idempotent, except ``seed_demo_account``:
it runs the nightly reset (``devtools.demo_account.reset``), which also
deletes the visitor data and every guest checkout placed before the run.
Each step must be called inside the target tenant's schema
(``django_tenants.utils.schema_context``), except ``ensure_acp_token``,
which writes a ``Tenant`` row in the public schema. Each returns a
``{action: count}`` dict so the command can report what it actually
changed rather than claiming success. ``seed_demo_store`` lists the steps
in order.
"""

from __future__ import annotations

import logging
import secrets

from django import db
from django.core.exceptions import (
    ValidationError as DjangoValidationError,
)
from django_tenants import utils as tenant_utils
from extra_settings.models import Setting

from devtools.demo_account.reset import reset_demo_account
from devtools.demo_account.seeding import showcase_settings
from devtools.demo_store import common
from devtools.demo_store.common import bump
from devtools.demo_store.content import (
    DEMO_COD_COST,
    DEMO_FAVICON_PATH,
    DEMO_LOGO_DARK_PATH,
    DEMO_LOGO_LIGHT_PATH,
    DEMO_MARKER,
    DEMO_SETTINGS,
    DEMO_STORE_DESCRIPTION,
    DEMO_STORE_DESCRIPTION_I18N,
)
from pay_way.enum.pay_way import PayWayEnum
from pay_way.models import PayWay
from shipping.models.provider import ShippingProvider
from tenant.models import Tenant
from user.services.subscription import ensure_default_newsletter_topic

logger = logging.getLogger(__name__)


def seed_settings() -> dict[str, int]:
    """Apply ``DEMO_SETTINGS`` to the tenant's extra_settings rows.

    Writes through ``Setting.validate()`` (the configured per-row
    validator) before saving: ``save()`` never calls ``clean()``, so a
    bare ORM write would happily store a BUSINESS_HOURS payload the
    storefront's ``isBusinessHours`` then rejects at render time,
    leaving the section silently blank.

    Rows are never CREATED here. All 92 defaults are provisioned by
    ``Setting.set_defaults_from_settings()`` during tenant creation, so
    a missing row means the schema is under-provisioned — reported, not
    papered over with a guessed ``value_type``.
    """
    report: dict[str, int] = {}
    for name, value in DEMO_SETTINGS.items():
        if callable(value):
            value = value()
        try:
            setting = Setting.objects.get(name=name)
        except Setting.DoesNotExist:
            logger.warning("Setting row %s is missing from this schema", name)
            bump(report, "missing")
            continue
        if setting.value == value:
            bump(report, "unchanged")
            continue
        setting.value = value
        setting.validate()
        setting.save()
        bump(report, "updated")
    return report


def seed_locales() -> dict[str, int]:
    """Make the demo store serve English as well as Greek.

    Everything this seeder writes is bilingual — 15 section overrides,
    8 blog posts, every category and product — and NONE of it is
    reachable while ``available_locales`` is empty. Empty means
    single-language on the default locale, so the storefront 404s
    ``/en`` and hides it from the switcher, the hreflang set and the
    sitemap. Verified on staging before this step existed: ``/en``
    answered 404 on a store whose every string had an English
    translation waiting.

    ``full_clean`` then ``save(update_fields=...)``: the validator is a
    field validator, which ``save()`` does not run, and the narrow
    update still goes through ``Tenant.save``, which bumps the
    ``cache_generation`` the cached ``tenant_resolve`` payload (where
    the storefront reads the locale list) is keyed by.
    """
    schema = db.connection.schema_name
    report: dict[str, int] = {}
    with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
        tenant = Tenant.objects.filter(schema_name=schema, is_demo=True).first()
        if tenant is None:
            return {"skipped_not_a_demo_tenant": 1}

        wanted = [tenant.default_locale or "el", "en"]
        # Deduplicate while keeping order: a store whose default IS `en`
        # would otherwise be given it twice, which the validator
        # rejects.
        locales = list(dict.fromkeys(wanted))
        if tenant.available_locales == locales:
            return {"unchanged": 1}

        tenant.available_locales = locales
        try:
            tenant.full_clean(exclude=["schema_name"])
        except DjangoValidationError as error:
            # The Tenant model refuses a locale whose legal documents
            # have no body in it, because the storefront 404s them —
            # which is the one thing those pages exist to prevent. That
            # is a CONTENT decision (somebody has to write or approve
            # the translation), so it is reported rather than raised:
            # a seeder that dies here takes every later step with it.
            bump(report, "blocked")
            logger.warning(
                "Not serving %s on %s yet: %s",
                ", ".join(locales),
                schema,
                "; ".join(
                    str(message)
                    for messages in error.message_dict.values()
                    for message in messages
                ),
            )
            return report
        tenant.save(update_fields=["available_locales"])
        bump(report, "updated")
    return report


def seed_newsletter() -> dict[str, int]:
    """Give the demo store the default newsletter topic its newsletter
    band subscribes to — the same one a new store gets at provisioning.

    The demo predates that provisioning step, so its band rendered
    nothing. Never touches a topic that already exists.
    """
    if ensure_default_newsletter_topic() is None:
        return {"unchanged": 1}
    return {"created": 1}


def seed_branding() -> dict[str, int]:
    """Give the demo store its favicon, its logo and its store line.

    Without one the storefront answers ``/favicon.ico`` with a 404 by
    design (an unbranded store shows the browser's default icon rather
    than another store's), which every browser logs as a console error
    and Lighthouse reports under best practices — measured on
    demo.grooveshop.space, 2026-09-22.

    The URL is built from the demo tenant's OWN primary domain, so the
    staging and production demo stores each point at their own host.
    ``core.utils.tenant_urls.get_tenant_base_url`` is not used: under
    this command ``connection.tenant`` is a schema-only stand-in with no
    domains, and that helper would fall back to the platform URL.
    """
    schema = db.connection.schema_name
    with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
        tenant = Tenant.objects.filter(schema_name=schema, is_demo=True).first()
        if tenant is None:
            return {"skipped_not_a_demo_tenant": 1}
        domain = (
            tenant.domains.filter(is_primary=True)
            .values_list("domain", flat=True)
            .first()
        )
        if not domain:
            return {"skipped_no_primary_domain": 1}

        changed = []
        for field, path in (
            ("favicon_url", DEMO_FAVICON_PATH),
            ("logo_light_url", DEMO_LOGO_LIGHT_PATH),
            ("logo_dark_url", DEMO_LOGO_DARK_PATH),
        ):
            url = f"https://{domain}{path}"
            if getattr(tenant, field) != url:
                setattr(tenant, field, url)
                changed.append(field)
        if tenant.store_description != DEMO_STORE_DESCRIPTION:
            tenant.store_description = DEMO_STORE_DESCRIPTION
            changed.append("store_description")
        if tenant.store_description_i18n != DEMO_STORE_DESCRIPTION_I18N:
            tenant.store_description_i18n = DEMO_STORE_DESCRIPTION_I18N
            changed.append("store_description_i18n")
        if not changed:
            return {"unchanged": 1}
        # The narrow update still goes through `Tenant.save`, which bumps
        # the generation the cached `tenant_resolve` payload is keyed by.
        tenant.save(update_fields=changed)
    return {"updated": len(changed)}


def seed_demo_account() -> dict[str, int]:
    """The two shared demo logins, and the settings that publish them.

    Gated on ``is_demo``, not merely on the command's guard: staging
    clones a real store, and a clone that passed the hostname check
    would otherwise start advertising a password on its login page.

    Runs the nightly RESET rather than a bare seed. The accounts'
    history is rebuilt from the dataset every night, so a seed that only
    added what was missing would leave whatever an older dataset wrote
    (four orders with no carrier rows, a gift card at full balance)
    until the next reset — and the two paths must end in the same state.
    """
    if not common.current_tenant_is_demo():
        return {"skipped_not_a_demo_tenant": 1}

    report = reset_demo_account()
    for name, value in showcase_settings().items():
        try:
            setting = Setting.objects.get(name=name)
        except Setting.DoesNotExist:
            logger.warning("Setting row %s is missing from this schema", name)
            bump(report, "settings_missing")
            continue
        if setting.value == value:
            bump(report, "settings_unchanged")
            continue
        setting.value = value
        setting.validate()
        setting.save()
        bump(report, "settings_updated")
    return report


def activate_default_carrier() -> dict[str, int]:
    """Switch on the flat-rate carrier for the showcase store.

    The migration seeds every provider row inactive — right for a live
    store, whose checkout is not a deploy's to change — and new tenants
    get this one activated at provisioning. The demo store predates
    both, and without it the delivery step rendered an empty panel: the
    heading "choose how you want to receive your order" over nothing,
    because ACS and BoxNow both gate on credentials this tenant has
    none of. Verified on demo-staging 2026-09-21.

    Only ever the flat-rate row: activating a courier the store has no
    credentials for would put an option in checkout that cannot quote.
    """
    report: dict[str, int] = {}
    activated = ShippingProvider.objects.filter(
        code="flat_rate", is_active=False
    ).update(is_active=True)
    bump(report, "activated" if activated else "unchanged")
    return report


def seed_pay_ways() -> dict[str, int]:
    """Price the demo store's cash-on-delivery option.

    Only the ``PAY_ON_DELIVERY`` row, only on a demo store: provisioning
    seeds it free, and every other pay way (BoxNow's pay-on-the-go, the
    online ones) keeps whatever it carries. The cost is the one field
    written, so a merchant-style edit to the rest of the row survives.
    """
    if not common.current_tenant_is_demo():
        return {"skipped_not_a_demo_tenant": 1}

    ids = list(
        PayWay.objects.filter(key=PayWayEnum.PAY_ON_DELIVERY).values_list(
            "id", flat=True
        )
    )
    # Amount AND currency, spelled out: ``PayWay.objects`` is not
    # djmoney-patched, so a ``Money`` here would reach the amount column
    # alone and leave ``cost_currency`` as it was.
    amount, currency = DEMO_COD_COST.amount, str(DEMO_COD_COST.currency)
    changed = (
        PayWay.objects.filter(id__in=ids)
        .exclude(cost=amount, cost_currency=currency)
        .update(cost=amount, cost_currency=currency)
    )
    return {"updated": changed} if changed else {"unchanged": 1}


def acp_token() -> str:
    """A fresh ACP bearer token.

    Empty ``Tenant.acp_bearer_token`` means "ACP disabled for this
    tenant" in the gateway, so the five-endpoint checkout-session
    lifecycle 401s until one exists.
    """
    return f"acp_{DEMO_MARKER}_{secrets.token_urlsafe(32)}"


def ensure_acp_token(tenant) -> dict[str, int]:
    """Mint an ACP bearer token when the tenant has none.

    Runs against the ``Tenant`` row in the PUBLIC schema, not inside the
    tenant schema. An existing token is never rotated — that would
    silently break whichever agent platform is already enrolled.
    """
    report: dict[str, int] = {}
    if tenant.acp_bearer_token:
        bump(report, "unchanged")
        return report
    tenant.acp_bearer_token = acp_token()
    tenant.save(update_fields=["acp_bearer_token"])
    bump(report, "minted")
    return report
