"""The admin's "Lift and test" for one of the store's suppressed inboxes.

In order, and each step only once the one before it held:

1. the row must suppress one of the store's inboxes (``inboxes.inbox_of``),
   whose address the store's own settings name: the row holds only a hash,
   so no other address can be sent to Resend.

Steps 2 to 5 hold the address's lock (``suppression.lock``), which every
event that suppresses or removes it takes too, so none of them changes the
row between the check and the delete:

2. the address's holds in this store must still be the ones the staff
   member was shown: the dialog carries their :func:`holds_version`, taken
   when it opened, and any change since (a newer event renewed a hold or
   wrote one, a removal lifted one) raises :class:`HoldChanged`;
3. a store whose mail the platform's Resend team carries shares that team's
   one suppression list with ``public`` and every other store, and a
   removal there clears the platform team's rows in all of them
   (``events.removed``). Such a store lifts only an address no other schema
   holds a platform-team suppression of (:func:`held_elsewhere`); any other
   is the platform staff's to lift. A store with its own sender has a list
   of its own;
4. one test send of the staff member's hourly allowance (``testsend.spend``);
5. over Resend, the address leaves the suppression list of the team that
   sends this store's mail (``resend.remove_suppression``), and only Resend's
   confirmation lets the next step run: a refusal, an error or an answer
   without the confirmation raises and leaves the row. The time taken just
   before the request is kept as that team's removal
   (``suppression.record_removal``), so a suppression event from before it,
   delivered late, cannot suppress the address again. Over SMTP there is no
   provider list, and this step does not apply. Then every hold of the
   address in this store is deleted, whichever team wrote it: the store's
   mail goes through one team only, whose list the address just left;
6. ``team.inbox_check`` is sent to the address through the transport the
   alerts use, as a test of the staff member's (``deliver_to`` with
   ``test_by``): its ``EmailLog`` row records who lifted it. If the address
   bounces later, the provider's event suppresses it again and the warning
   returns. If the mail server refuses the address itself at once for good
   (``core.retry.is_recipient_refused``: an SMTP 5xx for the recipient), no
   event will follow, so :func:`restore` puts a hold back. Any other failure
   (the transport's credentials, a Resend error, which is about the request
   and never the address: Resend accepts a suppressed address and reports
   it by event) says nothing of the address, and leaves it lifted.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

from django import db
from django.db.models import QuerySet
from django.utils import timezone, translation
from django_tenants import utils as tenant_utils

from core.utils.i18n import store_language
from emails import inboxes, resend, sender, setup, suppression, testsend
from emails import send as email_send
from emails.emails import CHECK_KEY
from emails.models import EmailSuppression
from emails.recipients import Recipient
from emails.registry import registry


class NotAnInbox(Exception):
    """The row does not suppress one of the store's own inboxes."""


class HoldChanged(Exception):
    """The address's holds changed (a newer event suppressed it again) or
    went since the staff member opened the dialog: nothing was lifted."""


class HeldElsewhere(Exception):
    """Another schema on the platform's Resend team holds a suppression of
    the address: lifting it is for the platform's staff."""


def held_elsewhere(address_hash: str) -> bool:
    """Whether a schema other than this one holds a suppression of
    *address_hash* on the platform's Resend team, of any scope: the
    removal's ``suppression.removed`` would clear it too
    (``events.removed``)."""
    for schema in suppression.every_schema():
        if schema == db.connection.schema_name:
            continue
        with tenant_utils.schema_context(schema):
            if EmailSuppression.objects.filter(
                address_hash=address_hash, team=suppression.Team.PLATFORM
            ).exists():
                return True
    return False


def holds_version(address_hash: str) -> str:
    """A fingerprint of every hold of *address_hash* in this schema (each
    one's id, team, scope and time): it changes when any hold is written,
    renewed or lifted."""
    holds = (
        EmailSuppression.objects.filter(address_hash=address_hash)
        .order_by("pk")
        .values_list("pk", "team", "scope", "held_since")
    )
    shown = "|".join(
        f"{pk}:{team}:{scope}:{held.isoformat() if held else ''}"
        for pk, team, scope, held in holds
    )
    return hashlib.sha256(shown.encode()).hexdigest()


def lift(
    user: Any,
    row: EmailSuppression,
    *,
    version: str,
    record: Callable[[QuerySet[EmailSuppression]], object],
) -> inboxes.SuppressedInbox:
    """Steps 1 to 5: lift the address *row* holds, its holds as the staff
    member was shown them (*version*, :func:`holds_version` when the dialog
    opened), at the provider, then here: every hold of it in this store
    goes, whichever team wrote it, since the store's mail now goes through
    one team only, whose list the address left. *record* is given the rows
    just before they are deleted (the admin's log of who removed them).

    Raises :class:`NotAnInbox`, :class:`HoldChanged`,
    :class:`HeldElsewhere`, ``testsend.Throttled``, ``locks.LockWaitRanOut``
    or the provider's failure (``resend.SuppressionNotRemoved``,
    ``resend.ResendNotConfigured``), each with the row kept. Returns the
    inbox, for :func:`test`.
    """
    inbox = inboxes.inbox_of(row)
    if inbox is None:
        raise NotAnInbox
    over_resend = setup.resend_is_selected()
    with suppression.lock(row.address_hash):
        if holds_version(row.address_hash) != version:
            raise HoldChanged
        rows = EmailSuppression.objects.filter(address_hash=row.address_hash)
        if (
            over_resend
            and not sender.own_sender()
            and held_elsewhere(row.address_hash)
        ):
            raise HeldElsewhere
        testsend.spend(user)
        if over_resend:
            removed_at = timezone.now()
            resend.remove_suppression(inbox.address)
            suppression.record_removal(
                row.address_hash, _sending_team(), removed_at
            )
        record(rows)
        rows.delete()
    return inbox


def _sending_team() -> str:
    """The Resend team that sends this store's mail now, whose list the
    lift removes the address from (``resend.api_key`` picks its key)."""
    if sender.own_sender():
        return suppression.Team.OWN
    return suppression.Team.PLATFORM


def restore(row: EmailSuppression) -> None:
    """Put back a hold for every email on the address of *row*, an
    inbox's hold :func:`lift` deleted, after the mail server refused the
    address for good at send time. No provider holds it (no event follows
    such a refusal), so it is a hold of ours alone: no team and no hold
    time, and no removal at the provider lifts it. A hold an event wrote
    meanwhile (a complaint, for marketing only) stays beside it, and
    blocks no alert. The owners' notices are kept apart
    (``EmailInboxNotice``), so they are not told again at once."""
    with suppression.lock(row.address_hash):
        EmailSuppression.objects.get_or_create(
            address_hash=row.address_hash,
            team="",
            scope=suppression.Scope.ALL,
            defaults={
                "recipient_masked": row.recipient_masked,
                "reason": row.reason,
                "source_log_id": row.source_log_id,
                "created_by_staff_id": row.created_by_staff_id,
            },
        )


def test(user: Any, inbox: inboxes.SuppressedInbox) -> None:
    """Step 6: send ``team.inbox_check`` to the lifted inbox as *user*'s
    test. A transport failure is raised, and is on the test's log row."""
    language = store_language()
    with translation.override(language):
        email_send.deliver_to(
            registry.get(CHECK_KEY),
            inbox,
            Recipient(address=inbox.address, language=language),
            test_by=user,
        )
