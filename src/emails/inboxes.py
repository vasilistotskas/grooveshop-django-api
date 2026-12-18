"""The store's own inboxes on the suppression list.

A store's alerts to its staff (``EmailType.to_store_inboxes``) go to the
addresses its ``Tenant`` row names (``recipients.STORE_INBOX_FIELDS``). When
one of them is suppressed (scope ``all``), every alert to it is skipped, as
for any address: the provider would drop the mail anyway, and writing to a
dead mailbox again hurts the sending domain. But a skip there is the store
losing its own order alerts, so it is never silent:

* the store admin shows it, on the dashboard and on the store profile next
  to the setting that names the address (``suppressed``);
* the store's owners are emailed at their own account addresses (a
  suppressed one is skipped like any other), when the row is written and on
  a later skip, at most
  once per ``EMAIL_INBOX_NOTICE_INTERVAL_HOURS`` (``report``,
  ``emails.tasks.tell_owners_inbox_suppressed``).

Whether an address is an inbox is decided by the address, not by the mail
that bounced: an owner who once ordered from the store with the same address
is the same inbox. The rows live in the store's schema, so nothing here runs
for the platform (``public``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django_stubs_ext import StrOrPromise
from django_tenants import utils as tenant_utils

from core.utils.i18n import store_language
from emails import optout
from emails.models import EmailLog, EmailSuppression
from emails.recipients import STORE_INBOX_FIELDS, Recipient
from emails.registry import registry
from emails.status import Status
from tenant import celery as tenant_celery
from tenant.enum import TenantMembershipRole
from tenant.membership import bound_tenant
from tenant.models import Tenant, UserTenantMembership
lazy from emails import tasks as email_tasks

Scope = EmailSuppression.Scope


@dataclass(frozen=True, slots=True)
class SuppressedInbox:
    """One of the store's inboxes that its alerts can no longer reach."""

    suppression: EmailSuppression
    #: The address, for the lift and its test only: never shown or logged.
    address: str
    #: The ``Tenant`` fields that name it (one address can be both).
    fields: tuple[str, ...]
    #: The store's alerts to it skipped since it was suppressed.
    skipped: int

    @property
    def labels(self) -> list[StrOrPromise]:
        """The names of those settings, as the store profile shows them."""
        return labels(self.fields)


def labels(fields: Sequence[str]) -> list[StrOrPromise]:
    """The store profile's names of these ``Tenant`` fields."""
    return [Tenant._meta.get_field(field).verbose_name for field in fields]


def _inboxes(tenant: Tenant) -> dict[str, tuple[str, tuple[str, ...]]]:
    """``{address hash: (address, the fields that name it)}``."""
    found: dict[str, tuple[str, tuple[str, ...]]] = {}
    for field in STORE_INBOX_FIELDS:
        address = getattr(tenant, field, "")
        if not address:
            continue
        key = optout.address_hash(address)
        known, fields = found.get(key, (address, ()))
        found[key] = (known, (*fields, field))
    return found


def _skipped_since(suppression: EmailSuppression) -> int:
    """The store's alerts to the inbox skipped since *suppression* began:
    only the types that go to its inboxes (``to_store_inboxes``), not other
    mail that happens to go to the same address (an order of the owner's)."""
    return EmailLog.objects.filter(
        status=Status.SKIPPED_SUPPRESSED,
        recipient_hash=suppression.address_hash,
        type_key__in=[
            each.key for each in registry.all_types() if each.to_store_inboxes
        ],
        created_at__gte=suppression.created_at,
    ).count()


def suppressed(tenant: Tenant) -> list[SuppressedInbox]:
    """*tenant*'s inboxes that are suppressed for every email, read in the
    schema the connection is on (the store's own)."""
    inboxes = _inboxes(tenant)
    if not inboxes:
        return []
    rows = EmailSuppression.objects.filter(
        address_hash__in=inboxes, scope=Scope.ALL
    ).order_by("created_at")
    return [
        SuppressedInbox(
            suppression=row,
            address=inboxes[row.address_hash][0],
            fields=inboxes[row.address_hash][1],
            skipped=_skipped_since(row),
        )
        for row in rows
    ]


def _match(suppression: EmailSuppression) -> tuple[str, tuple[str, ...]]:
    """``(address, fields)`` of the bound store's inbox this row
    suppresses, or ``("", ())`` for any other address, a marketing-only
    row, or no store bound. Reads no table."""
    tenant = bound_tenant()
    if tenant is None or suppression.scope != Scope.ALL:
        return "", ()
    return _inboxes(tenant).get(suppression.address_hash, ("", ()))


def named_by(suppression: EmailSuppression) -> tuple[str, ...]:
    """The ``Tenant`` fields that name the inbox this row suppresses; empty
    for any other row. For a list column: it reads no table."""
    return _match(suppression)[1]


def inbox_of(suppression: EmailSuppression) -> SuppressedInbox | None:
    """The bound store's inbox this row suppresses, or ``None`` for any
    other address, a marketing-only row, or no store bound."""
    address, fields = _match(suppression)
    if not fields:
        return None
    return SuppressedInbox(
        suppression=suppression,
        address=address,
        fields=fields,
        skipped=_skipped_since(suppression),
    )


def _interval() -> timedelta:
    return timedelta(hours=settings.EMAIL_INBOX_NOTICE_INTERVAL_HOURS)


def _notice_due(suppression: EmailSuppression, now: datetime) -> bool:
    told = suppression.owner_notified_at
    return told is None or told <= now - _interval()


def report(suppression: EmailSuppression) -> None:
    """Queue the owners' notice for *suppression* when it suppresses one of
    the bound store's inboxes and the last notice is older than the
    interval, so a skip inside the interval queues no task. Called when the
    row is written or widened to ``all`` (``suppression.suppress``) and on
    every skip because of it (``send_email``); the task claims the notice,
    so copies send once."""
    if not named_by(suppression):
        return
    if not _notice_due(suppression, timezone.now()):
        return
    tenant_celery.dispatch_on_commit(
        email_tasks.tell_owners_inbox_suppressed, [suppression.pk]
    )


def claim_notice(suppression: EmailSuppression) -> datetime | None:
    """Stamp ``owner_notified_at`` if a notice is due, in one conditional
    update, so two copies of the task cannot both send. Returns the stamp,
    or ``None`` when another copy (or an earlier notice within the
    interval) has it."""
    now = timezone.now()
    claimed = (
        EmailSuppression.objects.filter(pk=suppression.pk)
        .filter(
            Q(owner_notified_at__isnull=True)
            | Q(owner_notified_at__lte=now - _interval())
        )
        .update(owner_notified_at=now)
    )
    return now if claimed else None


def release_notice(
    suppression: EmailSuppression, stamp: datetime, previous: datetime | None
) -> None:
    """Undo :func:`claim_notice` after a send that failed, unless a later
    claim has replaced the stamp, so the task's retry can send it."""
    EmailSuppression.objects.filter(
        pk=suppression.pk, owner_notified_at=stamp
    ).update(owner_notified_at=previous)


def owners(inbox: SuppressedInbox) -> Sequence[Recipient]:
    """The bound store's active owners, at their own account addresses, in
    the store's language. One the store has suppressed (the inbox itself,
    when it is an owner's account address too) is skipped by ``send_email``
    as any suppressed address is, and its skip is logged.

    Memberships and accounts are platform identities: read in ``public``,
    where ``user_useraccount`` is the platform's table, not the store's
    customers.
    """
    tenant = bound_tenant()
    with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
        addresses = list(
            UserTenantMembership.objects.filter(
                tenant=tenant,
                role=TenantMembershipRole.OWNER,
                is_active=True,
                user__is_active=True,
            )
            .exclude(user__email="")
            .order_by("pk")
            .values_list("user__email", flat=True)
        )
    language = store_language()
    return [
        Recipient(address=address, language=language)
        for address in dict.fromkeys(addresses)
    ]
