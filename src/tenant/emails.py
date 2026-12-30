"""The platform's own mail: billing notices to a store, the password reset
and the notice of a changed second factor to its staff, and the operators' alerts about the platform itself (a failed
health check, a failed backup) and about a store's alert address that the
email provider suppressed. Their types, builders and samples.

Sent by the platform, from ``public``: a store's mail in the store's own
language, an operators' alert to ``settings.ADMINS`` in the platform's.
``Owner.PLATFORM`` types are never listed on a store's email page.
``emails.EmailsConfig`` imports this module at boot; ``tenant.billing`` and
``tenant.tasks`` choose WHEN to send and keep the bookkeeping after a send.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from django import urls
from django.conf import settings
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from django_stubs_ext import StrOrPromise
from django_tenants.utils import get_public_schema_urlconf

from core.utils.tenant_urls import get_tenant_api_base_url
from emails.declare import operator_alert, platform_email
from emails.inboxes import labels
from emails.models import EmailSuppression
from emails.recipients import Recipient
from emails.resend import DASHBOARD_SUPPRESSIONS_URL
from emails.types import Audience, RenderEnv
from tenant.credentials import tenant_site_name
from tenant.enum import StaffMfaChange, TenantPlan
from tenant.models import Tenant

BILLING_TEMPLATE_DIR = "emails/billing"
OPS_TEMPLATE_DIR = "emails/ops"

#: The sample store of the previews: an unsaved row, so nothing is read.
SAMPLE_STORE_NAME = "Acme Gadgets"
SAMPLE_OWNER_EMAIL = "owner@acme.example"


@dataclass(frozen=True, slots=True)
class BillingNotice:
    """A dunning notice to a store's owner about its plan term."""

    tenant: Tenant
    grace_days: int
    # The term the notice is about: billing runs only over stores that
    # have one (``paid_until__isnull=False``).
    paid_until: date


@dataclass(frozen=True, slots=True)
class BillingStageCopy:
    """The operators' record that *tenant* reached billing *stage*."""

    tenant: Tenant
    stage: int
    #: The stage's name (``expiring``, ``expired``, ``suspended``).
    slug: str


@dataclass(frozen=True, slots=True)
class StaffPasswordReset:
    """A staff member's "forgot password" link."""

    address: str
    #: The language of the store's admin that was asked, link included.
    language: str
    reset_url: str
    valid_minutes: int
    #: The store the staff member asked from, read in that store's schema:
    #: the mail is built under ``public``, which knows only the platform.
    store_name: str


@dataclass(frozen=True, slots=True)
class StaffMfaChanged:
    """A change of a staff member's second factor. It names no code, no
    secret and no address of a connection."""

    address: str
    language: str
    change: StaffMfaChange
    changed_at: datetime
    #: The page that asks for a password reset, on the admin of the change.
    reset_url: str
    #: The store in whose admin it was changed (``StaffPasswordReset``).
    store_name: str


def _store_name(tenant: Tenant) -> str:
    return tenant.store_name or tenant.name


def _owner(notice: BillingNotice) -> list[Recipient]:
    tenant = notice.tenant
    return [
        Recipient(
            address=tenant.owner_email,
            language=tenant.default_locale or settings.LANGUAGE_CODE,
        )
    ]


def _notice(notice: BillingNotice, env: RenderEnv) -> dict[str, Any]:
    tenant = notice.tenant
    store = _store_name(tenant)
    return {
        "store": store,
        "store_name": store,
        "plan_display": tenant.get_plan_display(),
        "is_trial": tenant.plan == TenantPlan.TRIAL,
        "paid_until": notice.paid_until,
        "date": date_format(notice.paid_until),
        "grace_days": notice.grace_days,
    }


def _stage_copy(copy: BillingStageCopy, env: RenderEnv) -> dict[str, Any]:
    tenant = copy.tenant
    return {
        "site": tenant_site_name(),
        "store_name": _store_name(tenant),
        "schema": tenant.schema_name,
        "plan": tenant.plan,
        "paid_until": tenant.paid_until,
        "stage": copy.stage,
        "slug": copy.slug,
    }


def _staff_reset(reset: StaffPasswordReset, env: RenderEnv) -> dict[str, Any]:
    return {
        "store_name": reset.store_name,
        "reset_url": reset.reset_url,
        "valid_minutes": reset.valid_minutes,
    }


def _staff_mfa(notice: StaffMfaChanged, env: RenderEnv) -> dict[str, Any]:
    return {
        "store_name": notice.store_name,
        "change": notice.change.value,
        "when": date_format(
            timezone.localtime(notice.changed_at), "SHORT_DATETIME_FORMAT"
        ),
        "reset_url": notice.reset_url,
    }


def _sample_notice(env: RenderEnv) -> BillingNotice:
    paid_until = timezone.localdate() + timedelta(days=7)
    return BillingNotice(
        tenant=Tenant(
            schema_name="acme",
            name="acme",
            store_name=SAMPLE_STORE_NAME,
            owner_email=SAMPLE_OWNER_EMAIL,
            plan=TenantPlan.PRO,
            paid_until=paid_until,
            default_locale=env.language,
        ),
        grace_days=7,
        paid_until=paid_until,
    )


def _sample_stage_copy(env: RenderEnv) -> BillingStageCopy:
    return BillingStageCopy(
        tenant=_sample_notice(env).tenant, stage=2, slug="expired"
    )


def _sample_staff_reset(env: RenderEnv) -> StaffPasswordReset:
    return StaffPasswordReset(
        address="staff@acme.example",
        language=env.language,
        reset_url="https://admin.acme.example/admin/reset/Mg/token/",
        valid_minutes=settings.PASSWORD_RESET_TIMEOUT // 60,
        store_name=SAMPLE_STORE_NAME,
    )


def _sample_staff_mfa(env: RenderEnv) -> StaffMfaChanged:
    return StaffMfaChanged(
        address="staff@acme.example",
        language=env.language,
        change=StaffMfaChange.REPLACED,
        changed_at=timezone.now(),
        reset_url="https://admin.acme.example/admin/password_reset/",
        store_name=SAMPLE_STORE_NAME,
    )


def _billing_notice(
    key: str,
    *,
    slug: str,
    title: StrOrPromise,
    description: StrOrPromise,
    subject: str,
) -> None:
    platform_email(
        key,
        title=title,
        description=description,
        audience=Audience.STORE_STAFF,
        templates=f"{BILLING_TEMPLATE_DIR}/{slug}",
        subject=subject,
        build_context=_notice,
        sample=_sample_notice,
        recipients=_owner,
    )


_billing_notice(
    "platform.billing_expiring",
    slug="expiring",
    title=_("Plan expiring"),
    description=_(
        "Tells a store's owner that the plan term ends soon, before the "
        "grace period starts."
    ),
    subject=gettext_noop("{store} — your plan expires on {date}"),
)
_billing_notice(
    "platform.billing_expired",
    slug="expired",
    title=_("Plan expired"),
    description=_(
        "Tells a store's owner that the plan term has ended and when the "
        "store will be suspended."
    ),
    subject=gettext_noop("{store} — your plan has expired"),
)
_billing_notice(
    "platform.billing_suspended",
    slug="suspended",
    title=_("Store suspended"),
    description=_(
        "Tells a store's owner that the store was suspended for an unpaid "
        "plan and how to bring it back."
    ),
    subject=gettext_noop("{store} — your store has been suspended"),
)
operator_alert(
    "platform.billing_stage_copy",
    title=_("Billing stage reached"),
    description=_(
        "Tells the platform's operators that a store reached the expired "
        "or the suspended billing stage."
    ),
    templates="emails/billing/stage_copy",
    subject=gettext_noop("[{site}] Tenant billing stage {stage}: {schema}"),
    build_context=_stage_copy,
    sample=_sample_stage_copy,
)
platform_email(
    "platform.staff_password_reset",
    title=_("Staff password reset"),
    description=_(
        "The link a store's staff member asked for to choose a new admin "
        "password."
    ),
    audience=Audience.STORE_STAFF,
    templates="emails/staff/password_reset",
    subject=gettext_noop("Choose a new password for {store_name}"),
    build_context=_staff_reset,
    sample=_sample_staff_reset,
    recipients=lambda reset: [Recipient(reset.address, reset.language)],
)
platform_email(
    "platform.staff_mfa_changed",
    title=_("Two-step verification changed"),
    description=_(
        "Tells a store's staff member that an authenticator app was "
        "connected to their account or removed, or that new recovery codes "
        "were made, and what to do if it was not them."
    ),
    audience=Audience.STORE_STAFF,
    templates="emails/staff/mfa_changed",
    subject=gettext_noop("Two-step verification changed for {store_name}"),
    build_context=_staff_mfa,
    sample=_sample_staff_mfa,
    recipients=lambda notice: [Recipient(notice.address, notice.language)],
)


@dataclass(frozen=True, slots=True)
class HealthAlert:
    """The components that failed the health check, and what each said."""

    failed: tuple[str, ...]
    errors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BackupFailed:
    """The scheduled database backup failed: it could not be dispatched,
    or the dump failed after its last attempt."""

    error: str


def _health_alert(alert: HealthAlert, env: RenderEnv) -> dict[str, Any]:
    return {
        "site": tenant_site_name(),
        "components": ", ".join(alert.failed),
        "errors": alert.errors,
    }


def _backup_failed(alert: BackupFailed, env: RenderEnv) -> dict[str, Any]:
    return {"site": tenant_site_name(), "error": alert.error}


operator_alert(
    "platform.health_alert",
    title=_("System health check failed"),
    description=_(
        "Tells the platform's operators that the database, the cache or "
        "the media storage failed its health check."
    ),
    templates=f"{OPS_TEMPLATE_DIR}/health_alert",
    subject=gettext_noop(
        "[{site}] CRITICAL: System Health Check Failed ({components})"
    ),
    build_context=_health_alert,
    sample=lambda env: HealthAlert(
        failed=("cache",),
        errors=(
            (
                "Cache health check failed: Redis cannot persist to disk "
                "(aof_last_write_status=err) — check free space on its volume"
            ),
        ),
    ),
)
operator_alert(
    "platform.backup_failed",
    title=_("Scheduled backup failed"),
    description=_(
        "Tells the platform's operators that the scheduled database "
        "backup failed."
    ),
    templates=f"{OPS_TEMPLATE_DIR}/backup_failed",
    subject=gettext_noop("[{site}] ALERT: Scheduled Database Backup Failed"),
    build_context=_backup_failed,
    sample=lambda env: BackupFailed(error="Broker unreachable"),
)


@dataclass(frozen=True, slots=True)
class StoreInboxSuppressed:
    """A store's alert address that the email provider suppressed for
    every email, as the store's schema holds it (``emails.inboxes``). Read
    there by ``emails.tasks.tell_platform_inbox_suppressed``: the mail is
    built under ``public``, which has no store's rows, and it holds no
    address, only the masked form and the settings that name it."""

    tenant: Tenant
    address_masked: str
    #: The ``Tenant`` fields that name the address.
    fields: tuple[str, ...]
    reason: str
    #: Each provider team that holds it (``EmailSuppression.Team``), ``""``
    #: for a hold whose team is unknown (written before holds had teams).
    teams: tuple[str, ...]
    since: datetime
    #: The oldest hold, linked to in the store's own admin.
    hold_id: int
    #: The store's API origin (``get_tenant_api_base_url`` in its schema),
    #: where its admin is served.
    store_api_url: str


def _team_label(team: str) -> StrOrPromise:
    """What lifts the hold, for the operators. A team's hold: that team's
    suppressions page at the provider, which opens on the team chosen in
    the dashboard, so the notice names the team to choose (a store's own
    team is the one its sending key is in, ``emails.resend.api_key``). A
    hold of unknown team: either team's page (``emails.events._clear``).
    One no provider holds (``Team.NONE``): a deletion in the store's
    admin."""
    match team:
        case "":
            return _(
                "Unknown team: remove the address on either team's "
                "suppressions page at the email provider"
            )
        case EmailSuppression.Team.PLATFORM:
            return _("The platform's team at the email provider")
        case EmailSuppression.Team.OWN:
            return _(
                "The team at the email provider of the store's own sending key"
            )
        case EmailSuppression.Team.NONE:
            return _("No provider: delete the hold in the store's admin")
    raise ValueError(f"Unknown provider team: {team!r}")


def _store_inbox_suppressed(
    notice: StoreInboxSuppressed, env: RenderEnv
) -> dict[str, Any]:
    tenant = notice.tenant
    return {
        "site": tenant_site_name(),
        "store": _store_name(tenant),
        "address": notice.address_masked,
        "settings": ", ".join(str(label) for label in labels(notice.fields)),
        "reason": EmailSuppression.Reason(notice.reason).label,
        "teams": ", ".join(str(_team_label(team)) for team in notice.teams),
        "since": date_format(timezone.localtime(notice.since)),
        "store_url": get_tenant_api_base_url()
        + urls.reverse(
            "platform_admin:tenant_tenant_change",
            # The platform's own urlconf: the mail is built without a
            # request to take it from.
            urlconf=get_public_schema_urlconf(),
            args=[tenant.pk],
        ),
        "hold_url": notice.store_api_url
        + urls.reverse(
            "admin:emails_emailsuppression_change",
            urlconf=settings.ROOT_URLCONF,
            args=[notice.hold_id],
        ),
        "resend_url": DASHBOARD_SUPPRESSIONS_URL,
    }


def _sample_store_inbox_suppressed(env: RenderEnv) -> StoreInboxSuppressed:
    return StoreInboxSuppressed(
        tenant=Tenant(pk=1, name=SAMPLE_STORE_NAME),
        address_masked="o***@a***.example",
        fields=("contact_email",),
        reason=EmailSuppression.Reason.HARD_BOUNCE,
        teams=(EmailSuppression.Team.PLATFORM,),
        since=timezone.now(),
        hold_id=1,
        store_api_url="https://api.acme.example",
    )


operator_alert(
    "platform.store_inbox_suppressed",
    title=_("A store's alerts are not reaching its address"),
    description=_(
        "Tells the platform's operators that the email provider suppressed "
        "an address a store's alerts go to, so they can take it off the "
        "provider's suppression list once the mailbox accepts mail."
    ),
    templates=f"{OPS_TEMPLATE_DIR}/store_inbox_suppressed",
    subject=gettext_noop(
        "[{site}] {store}: the store's alerts are not reaching {address}"
    ),
    build_context=_store_inbox_suppressed,
    sample=_sample_store_inbox_suppressed,
)
