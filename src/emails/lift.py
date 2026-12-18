"""The admin's "Lift and test" for one of the store's suppressed inboxes.

In order, and each step only once the one before it held:

1. the row must suppress one of the store's inboxes (``inboxes.inbox_of``),
   whose address the store's own settings name: the row holds only a hash,
   so no other address can be sent to Resend;
2. a store whose mail the platform's Resend team carries shares that team's
   one suppression list with ``public`` and the other such stores, and a
   removal there clears the address in all of them (``events.removed``).
   Such a store lifts only an address no other of those schemas holds a
   suppression for (:func:`held_elsewhere`); any other is the platform
   staff's to lift. A store with its own sender has a list of its own;
3. one test send of the staff member's hourly allowance (``testsend.spend``);
4. over Resend, the address leaves the suppression list of the team that
   sends this store's mail (``resend.remove_suppression``), and only Resend's
   confirmation lets the next step run: a refusal, an error or an answer
   without the confirmation raises and leaves the row. Over SMTP there is no
   provider list, and this step does not apply;
5. our row is deleted;
6. ``team.inbox_check`` is sent to the address through the transport the
   alerts use, as a test of the staff member's (``deliver_to`` with
   ``test_by``): its ``EmailLog`` row records who lifted it. If the address
   bounces again, the provider's event suppresses it again and the warning
   returns.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django import db
from django.db.models import QuerySet
from django.utils import translation
from django_tenants import utils as tenant_utils

from core.utils.i18n import store_language
from emails import inboxes, resend, sender, setup, testsend
from emails import send as email_send
from emails.emails import CHECK_KEY
from emails.models import EmailSuppression
from emails.recipients import Recipient
from emails.registry import registry


class NotAnInbox(Exception):
    """The row does not suppress one of the store's own inboxes."""


class HeldElsewhere(Exception):
    """Another schema on the platform's Resend team holds a suppression of
    the address: lifting it is for the platform's staff."""


def held_elsewhere(address_hash: str) -> bool:
    """Whether a schema other than this one that shares the platform's
    Resend team (``setup.platform_team_schemas``) holds a suppression of
    *address_hash*, of any scope: ``events.removed`` would clear it too."""
    for schema in setup.platform_team_schemas():
        if schema == db.connection.schema_name:
            continue
        with tenant_utils.schema_context(schema):
            if EmailSuppression.objects.filter(
                address_hash=address_hash
            ).exists():
                return True
    return False


def lift(
    user: Any,
    suppression: EmailSuppression,
    *,
    record: Callable[[QuerySet[EmailSuppression]], object],
) -> inboxes.SuppressedInbox:
    """Steps 1 to 5: lift *suppression* at the provider, then here.
    *record* is given the row just before it is deleted (the admin's log
    of who removed it).

    Raises :class:`NotAnInbox`, :class:`HeldElsewhere`,
    ``testsend.Throttled``, or the provider's
    failure (``resend.SuppressionNotRemoved``, ``resend.ResendNotConfigured``),
    each with the row kept. Returns the inbox, for :func:`test`.
    """
    inbox = inboxes.inbox_of(suppression)
    if inbox is None:
        raise NotAnInbox
    if (
        setup.resend_is_selected()
        and not sender.own_sender()
        and held_elsewhere(suppression.address_hash)
    ):
        raise HeldElsewhere
    testsend.spend(user)
    if setup.resend_is_selected():
        resend.remove_suppression(inbox.address)
    rows = EmailSuppression.objects.filter(pk=suppression.pk)
    record(rows)
    rows.delete()
    return inbox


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
