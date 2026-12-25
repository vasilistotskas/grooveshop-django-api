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
  a later skip, each owner at most once per
  ``EMAIL_INBOX_NOTICE_INTERVAL_HOURS`` per inbox (``report``,
  ``emails.tasks.tell_owners_inbox_suppressed``, ``EmailInboxNotice``);
* the platform's operators are emailed once per hold, when it is written
  (``report_new_hold``, ``emails.tasks.tell_platform_inbox_suppressed``):
  they take the address off the provider's list in its dashboard, whose
  ``suppression.removed`` lifts the hold (``emails.events.removed``). A store
  cannot lift it itself: the provider's list is shared, and removing from it
  takes a key the stores' sending keys are not.

Once an inbox has no hold for every email, the store can send it a test
(``emails.inbox_check``).

Whether an address is an inbox is decided by the address, not by the mail
that bounced: an owner who once ordered from the store with the same address
is the same inbox. The rows live in the store's schema, so nothing here runs
for the platform (``public``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from django import db
from django.conf import settings
from django.db import models
from django.utils import timezone
from django_stubs_ext import StrOrPromise
from django_tenants import utils as tenant_utils

from core.utils.i18n import store_language
from emails import optout
from emails.log import mask_address
from emails.models import EmailInboxNotice, EmailLog, EmailSuppression
from emails.recipients import STORE_INBOX_FIELDS, Recipient
from emails.registry import registry
from emails.status import Status
from tenant import celery as tenant_celery
from tenant.enum import TenantMembershipRole
from tenant.membership import bound_tenant
from tenant.models import Tenant, UserTenantMembership
lazy from emails import tasks as email_tasks

Scope = EmailSuppression.Scope


@dataclass(frozen=True, slots=True, kw_only=True)
class StoreInbox:
    """An address the store's alerts go to."""

    #: The address, for sending to it only: never shown or logged.
    address: str
    #: The ``Tenant`` fields that name it (one address can be both).
    fields: tuple[str, ...]

    @property
    def labels(self) -> list[StrOrPromise]:
        """The names of those settings, as the store profile shows them."""
        return labels(self.fields)

    @property
    def masked(self) -> str:
        """The address as staff are shown it (``emails.log.mask_address``)."""
        return mask_address(self.address)


@dataclass(frozen=True, slots=True, kw_only=True)
class SuppressedInbox(StoreInbox):
    """One of the store's inboxes that its alerts can no longer reach."""

    suppression: EmailSuppression
    #: The store's alerts to it skipped since it was suppressed.
    skipped: int


def labels(fields: Sequence[str]) -> list[StrOrPromise]:
    """The store profile's names of these ``Tenant`` fields."""
    names = []
    for field in fields:
        model_field = Tenant._meta.get_field(field)
        assert isinstance(model_field, models.Field)
        names.append(model_field.verbose_name)
    return names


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


def unheld(tenant: Tenant) -> list[StoreInbox]:
    """*tenant*'s inboxes that no hold for every email suppresses (read in
    the store's schema): the ones its alerts reach, and the only ones it
    can send a test to (``emails.inbox_check``)."""
    inboxes = _inboxes(tenant)
    held = set(
        EmailSuppression.objects.filter(
            address_hash__in=inboxes, scope=Scope.ALL
        ).values_list("address_hash", flat=True)
    )
    return [
        StoreInbox(address=address, fields=fields)
        for key, (address, fields) in inboxes.items()
        if key not in held
    ]


def suppressed(tenant: Tenant) -> list[SuppressedInbox]:
    """*tenant*'s inboxes that are suppressed for every email, read in the
    schema the connection is on (the store's own). One entry per inbox,
    with its oldest hold for every email when several teams hold it."""
    inboxes = _inboxes(tenant)
    if not inboxes:
        return []
    rows = EmailSuppression.objects.filter(
        address_hash__in=inboxes, scope=Scope.ALL
    ).order_by("created_at", "pk")
    oldest: dict[str, EmailSuppression] = {}
    for row in rows:
        oldest.setdefault(row.address_hash, row)
    return [
        SuppressedInbox(
            suppression=row,
            address=inboxes[key][0],
            fields=inboxes[key][1],
            skipped=_skipped_since(row),
        )
        for key, row in oldest.items()
    ]


def _match(suppression: EmailSuppression) -> tuple[str, tuple[str, ...]]:
    """``(address, fields)`` of the bound store's inbox this row
    suppresses, or ``("", ())`` for any other address, a marketing-only
    row, or no store bound. Only in a store's schema: on ``public`` the
    platform's own ``Tenant`` row can be bound (a request to the platform's
    host), and its addresses are no store's inboxes. Reads no table."""
    tenant = bound_tenant()
    if (
        tenant is None
        or db.connection.schema_name == tenant_utils.get_public_schema_name()
        or suppression.scope != Scope.ALL
    ):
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


def oldest_hold(address_hash: str) -> EmailSuppression | None:
    """The oldest hold that suppresses *address_hash* for every email, the
    one the store's alerts were first skipped by; ``None`` when there is
    none (lifted, or marketing only)."""
    return (
        EmailSuppression.objects.filter(
            address_hash=address_hash, scope=Scope.ALL
        )
        .order_by("created_at", "pk")
        .first()
    )


def _since(now: datetime) -> datetime:
    return now - timedelta(hours=settings.EMAIL_INBOX_NOTICE_INTERVAL_HOURS)


def told_recently(address_hash: str, now: datetime) -> set[str]:
    """The owners (by address hash) told about this inbox within
    ``EMAIL_INBOX_NOTICE_INTERVAL_HOURS`` of *now*."""
    return set(
        EmailInboxNotice.objects.filter(
            address_hash=address_hash, notified_at__gt=_since(now)
        ).values_list("recipient_hash", flat=True)
    )


def mark_told(address_hash: str, recipient_hash: str, now: datetime) -> None:
    """Keep *now* as the time this owner was last told about this inbox."""
    EmailInboxNotice.objects.update_or_create(
        address_hash=address_hash,
        recipient_hash=recipient_hash,
        defaults={"notified_at": now},
    )


def report_new_hold(suppression: EmailSuppression) -> None:
    """A hold for every email was just written (``suppression.suppress``):
    when it suppresses one of the bound store's inboxes, queue the platform
    operators' notice, once per hold, since they are the ones who take the
    address off the provider's list, and the owners' (:func:`report`)."""
    if not named_by(suppression):
        return
    tenant_celery.dispatch_on_commit(
        email_tasks.tell_platform_inbox_suppressed, [suppression.address_hash]
    )
    report(suppression)


def report(suppression: EmailSuppression) -> None:
    """Queue the owners' notice for the inbox *suppression* holds, when it
    is one of the bound store's inboxes and an owner is due: one not told
    about it within the interval (a new owner, or one an earlier task did
    not reach), so a skip with every owner told queues no task. A store
    with no owner queues it all the same, and its task logs the skip.
    Called when a hold for every email is written (:func:`report_new_hold`)
    and on every skip because of one (``send_email``); the task checks
    each owner again under its lock, so copies tell each owner once."""
    if not named_by(suppression):
        return
    current = {optout.address_hash(each) for each in _owner_addresses()}
    told = told_recently(suppression.address_hash, timezone.now())
    if current and current <= told:
        return
    tenant_celery.dispatch_on_commit(
        email_tasks.tell_owners_inbox_suppressed, [suppression.address_hash]
    )


def _owner_addresses() -> list[str]:
    """The bound store's active owners' own account addresses, once each.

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
    return list(dict.fromkeys(addresses))


def owners(inbox: SuppressedInbox) -> Sequence[Recipient]:
    """The bound store's active owners, at their own account addresses, in
    the store's language. One the store has suppressed (the inbox itself,
    when it is an owner's account address too) is skipped by ``send_email``
    as any suppressed address is, and its skip is logged."""
    language = store_language()
    return [
        Recipient(address=address, language=language)
        for address in _owner_addresses()
    ]
