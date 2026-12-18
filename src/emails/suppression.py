"""The suppression list: addresses a store (or the platform) must not write
to again.

A row is written from a provider event (``emails.events``): a hard bounce
suppresses every email, a spam complaint only marketing (owner decision D7:
a complaint about a newsletter is no reason to withhold a receipt). Rows
hold a hash and a masked form only, and are kept until removed. A row that
suppresses one of the store's own inboxes is reported to the store
(``emails.inboxes``).

A row written from an event records the hold it mirrors: the provider's
team whose endpoint reported it (``team``) and the time of the latest event
that suppressed the address (``held_since``). A removal at the provider
(``emails.events.removed``, the admin's lift) lifts only a hold of its own
team made before it, and leaves its time (``EmailSuppressionRemoval``) so a
suppression event older than the removal, delivered late, cannot suppress
the address again. Every writer of an address's rows takes :func:`lock`.
"""

from __future__ import annotations

import logging
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime

from django_tenants import utils as tenant_utils

from core.db import locks
from emails import inboxes, optout
from emails.models import EmailLog, EmailSuppression, EmailSuppressionRemoval
from emails.types import EmailType
from tenant.models import Tenant

logger = logging.getLogger(__name__)

Reason = EmailSuppression.Reason
Scope = EmailSuppression.Scope
Team = EmailSuppression.Team


def blocking(address: str, email_type: EmailType) -> EmailSuppression | None:
    """The row that suppresses *address* for this type, or ``None``: ``ALL``
    blocks every type, ``MARKETING`` only a marketing one."""
    scopes = [Scope.ALL]
    if email_type.opt_out_applies:
        scopes.append(Scope.MARKETING)
    return EmailSuppression.objects.filter(
        address_hash=optout.address_hash(address), scope__in=scopes
    ).first()


def lock(address_hash: str) -> AbstractContextManager[None]:
    """Hold the lock every writer of this address's suppressions takes:
    an event that suppresses it, a removal and the lift each read, decide
    and write in turn, so none acts on what another is changing. One key
    for every schema, since the platform's team spans them."""
    return locks.held_across_calls(f"emails:suppression:{address_hash}")


def every_schema() -> list[str]:
    """``public`` and every store, suspended ones included: where a row of
    the platform's team can be."""
    stores = Tenant.objects.stores().order_by("schema_name")
    return [tenant_utils.get_public_schema_name()] + list(
        stores.values_list("schema_name", flat=True)
    )


def _ledger(team: str) -> tenant_utils.schema_context | nullcontext[None]:
    """Where *team*'s removals are kept: ``public`` for the platform's one
    list, the current store's schema for its own team."""
    if team == Team.PLATFORM:
        return tenant_utils.schema_context(
            tenant_utils.get_public_schema_name()
        )
    return nullcontext()


def record_removal(address_hash: str, team: str, removed_at: datetime) -> None:
    """Keep *removed_at* as the time *team* last removed the address,
    unless a later removal is already kept."""
    with _ledger(team):
        row, created = EmailSuppressionRemoval.objects.get_or_create(
            address_hash=address_hash,
            team=team,
            defaults={"removed_at": removed_at},
        )
        if not created and row.removed_at < removed_at:
            EmailSuppressionRemoval.objects.filter(pk=row.pk).update(
                removed_at=removed_at
            )


def _removed_after(address_hash: str, team: str, at: datetime) -> bool:
    with _ledger(team):
        return EmailSuppressionRemoval.objects.filter(
            address_hash=address_hash, team=team, removed_at__gt=at
        ).exists()


def suppress(
    log: EmailLog,
    *,
    reason: str,
    scope: str,
    team: str,
    occurred_at: datetime,
) -> None:
    """Suppress the recipient of *log*, from an event of *team*'s that
    happened at *occurred_at*. A row without a recipient (a skip) has no
    address to suppress.

    An event older than *team*'s last removal of the address is about a
    hold that is gone and changes nothing. A wider scope replaces a narrower
    one (a bounce after a complaint), never the reverse. A newer event
    moves the row's hold to its team and time; an older one leaves them. A
    row added by hand keeps no provider hold unless an event widens it.
    """
    if not log.recipient_hash:
        return
    with lock(log.recipient_hash):
        if _removed_after(log.recipient_hash, team, occurred_at):
            logger.info(
                "Suppression event dropped: the provider removed the "
                "address after it",
                extra={"email_log_id": log.pk},
            )
            return
        row, created = EmailSuppression.objects.get_or_create(
            address_hash=log.recipient_hash,
            defaults={
                "recipient_masked": log.recipient_masked,
                "reason": reason,
                "scope": scope,
                "source_log": log,
                "team": team,
                "held_since": occurred_at,
            },
        )
        if created:
            inboxes.report(row)
            return
        fields = []
        widened = row.scope == Scope.MARKETING and scope == Scope.ALL
        if widened:
            row.scope = Scope.ALL
            row.reason = reason
            row.source_log = log
            fields += ["scope", "reason", "source_log"]
        if row.reason != Reason.MANUAL and (
            row.held_since is None or occurred_at > row.held_since
        ):
            row.team = team
            row.held_since = occurred_at
            fields += ["team", "held_since"]
        if fields:
            row.save(update_fields=[*fields, "updated_at"])
        if widened:
            inboxes.report(row)
