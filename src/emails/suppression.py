"""The suppression list: addresses a store (or the platform) must not write
to again.

A hold is written from a provider event (``emails.events``): a hard bounce
suppresses every email, a spam complaint only marketing (owner decision D7:
a complaint about a newsletter is no reason to withhold a receipt). Rows
hold a hash and a masked form only, and are kept until removed.

A hold is keyed by the address, the provider team that suppressed it
(``team``, the team whose endpoint reported the event; ``Team.NONE`` for a
hold no provider holds, which the next release writes when the mail server
refuses a store's test) and its scope, and keeps the time of its team's
latest event of that scope (``held_since``).
In this release an address still has one row (``address_hash`` is unique
until the release before stops writing by it): a hold of another team or
scope widens a marketing one to every email and leaves one for every email
as it is (``_widen_the_one_row``). The next release keeps each team's hold
of each scope on its own row, each lifted on its own. The address is blocked while any hold whose scope covers
the email is there (:func:`blocking`). A removal at the provider
(``emails.events.removed``: the platform's operators remove the address in
Resend's dashboard; nothing here calls Resend to remove one) lifts only its
own team's holds made before it, and leaves its time
(``EmailSuppressionRemoval``) so a suppression event older than the
removal, delivered late, cannot suppress the address again. A hold written
before holds had teams has no team (``""``: unknown): a removal at the
provider by either team lifts it when it was written before the removal
(``emails.events._clear``), and the next event about the address whose
scope covers it gives it that event's team (``_widen_the_one_row``). Every
writer of an address's holds takes :func:`lock`.
"""

from __future__ import annotations

import logging
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime

from django.db import IntegrityError
from django_tenants import utils as tenant_utils

from core.db import locks
from emails import optout
from emails.models import EmailLog, EmailSuppression, EmailSuppressionRemoval
from emails.types import EmailType
from tenant.models import Tenant

logger = logging.getLogger(__name__)

Reason = EmailSuppression.Reason
Scope = EmailSuppression.Scope
Team = EmailSuppression.Team


def blocking(address: str, email_type: EmailType) -> EmailSuppression | None:
    """A hold that suppresses *address* for this type, or ``None``: ``ALL``
    blocks every type, ``MARKETING`` only a marketing one. The oldest, when
    several do."""
    scopes = [Scope.ALL]
    if email_type.opt_out_applies:
        scopes.append(Scope.MARKETING)
    return (
        EmailSuppression.objects.filter(
            address_hash=optout.address_hash(address), scope__in=scopes
        )
        .order_by("created_at", "pk")
        .first()
    )


def lock(address_hash: str) -> AbstractContextManager[None]:
    """Hold the lock every writer of this address's suppressions takes:
    an event that suppresses it, a removal and the admin's deletion each
    read, decide and write in turn, so none acts on what another is changing. One key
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
    """Hold the recipient of *log* (:func:`hold`), *log* being the message
    the event is about. A row without a recipient (a skip) has no address
    to suppress."""
    if not log.recipient_hash:
        return
    hold(
        log.recipient_hash,
        log.recipient_masked,
        source_log=log,
        reason=reason,
        scope=scope,
        team=team,
        occurred_at=occurred_at,
    )


def _widen_the_one_row(
    address_hash: str,
    *,
    source_log: EmailLog | None,
    reason: str,
    scope: str,
    team: str,
    occurred_at: datetime,
) -> None:
    """The address already has a hold of another team or scope, and
    ``address_hash`` is still unique (``0009_suppression_holds``): keep the
    one row. A hold for every email replaces a marketing one, never the
    reverse, and a hold of unknown team (written before holds had teams)
    becomes this event's team's when the event's scope covers it: the
    provider holds the address for that team, so that team's removal lifts
    it. The next release, with the unique dropped, keeps each hold on its
    own row instead."""
    row = EmailSuppression.objects.get(address_hash=address_hash)
    every_email = scope == EmailSuppression.Scope.ALL
    widens = row.scope == EmailSuppression.Scope.MARKETING and every_email
    adopts = not row.team and (every_email or scope == row.scope)
    if widens or adopts:
        row.scope = scope
        row.reason = reason
        row.source_log = source_log
        row.team = team
        row.held_since = occurred_at
        row.save(
            update_fields=[
                "scope",
                "reason",
                "source_log",
                "team",
                "held_since",
                "updated_at",
            ]
        )


def hold(
    address_hash: str,
    recipient_masked: str,
    *,
    source_log: EmailLog | None,
    reason: str,
    scope: str,
    team: str,
    occurred_at: datetime,
) -> None:
    """Hold the address, from an event of *team*'s that happened at
    *occurred_at*, in *scope*; *source_log* is the message it is about.

    An event older than *team*'s last removal of the address is about a
    hold that is gone and changes nothing. Otherwise it writes *team*'s
    hold of this scope, or, when there is one, moves it to this event when
    the event is newer (an older one, delivered late, leaves it), so the
    hold's time is always its team's latest event of the scope. A hold of
    another or an unknown team, or of another scope, keeps the address's one
    row (``_widen_the_one_row``).
    """
    with lock(address_hash):
        if _removed_after(address_hash, team, occurred_at):
            logger.info(
                "Suppression event dropped: the provider removed the "
                "address after it",
                extra={"email_log_id": source_log.pk if source_log else None},
            )
            return
        try:
            row, created = EmailSuppression.objects.get_or_create(
                address_hash=address_hash,
                team=team,
                scope=scope,
                defaults={
                    "recipient_masked": recipient_masked,
                    "reason": reason,
                    "source_log": source_log,
                    "held_since": occurred_at,
                },
            )
        except IntegrityError:
            _widen_the_one_row(
                address_hash,
                source_log=source_log,
                reason=reason,
                scope=scope,
                team=team,
                occurred_at=occurred_at,
            )
            return
        if created:
            return
        if row.held_since is None or occurred_at > row.held_since:
            row.reason = reason
            row.source_log = source_log
            row.held_since = occurred_at
            row.save(
                update_fields=[
                    "reason",
                    "source_log",
                    "held_since",
                    "updated_at",
                ]
            )
