"""The admin's "Lift and test" for one of the store's suppressed inboxes.

In order, and each step only once the one before it held:

1. the row must suppress one of the store's inboxes (``inboxes.inbox_of``),
   whose address the store's own settings name: the row holds only a hash,
   so no other address can be sent to Resend;
2. one test send of the staff member's hourly allowance (``testsend.spend``);
3. over Resend, the address leaves the suppression list of the team that
   sends this store's mail (``resend.remove_suppression``), and only Resend's
   confirmation lets the next step run: a refusal, an error or an answer
   without the confirmation raises and leaves the row. Over SMTP there is no
   provider list, and this step does not apply;
4. our row is deleted;
5. ``team.inbox_check`` is sent to the address through the transport the
   alerts use, as a test of the staff member's (``deliver_to`` with
   ``test_by``): its ``EmailLog`` row records who lifted it. If the address
   bounces again, the provider's event suppresses it again and the warning
   returns.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.db.models import QuerySet
from django.utils import translation

from core.utils.i18n import store_language
from emails import inboxes, resend, setup, testsend
from emails import send as email_send
from emails.emails import CHECK_KEY
from emails.models import EmailSuppression
from emails.recipients import Recipient
from emails.registry import registry


class NotAnInbox(Exception):
    """The row does not suppress one of the store's own inboxes."""


def lift(
    user: Any,
    suppression: EmailSuppression,
    *,
    record: Callable[[QuerySet[EmailSuppression]], object],
) -> inboxes.SuppressedInbox:
    """Steps 1 to 4: lift *suppression* at the provider, then here.
    *record* is given the row just before it is deleted (the admin's log
    of who removed it).

    Raises :class:`NotAnInbox`, ``testsend.Throttled``, or the provider's
    failure (``requests.RequestException``, ``resend.SuppressionNotRemoved``,
    ``resend.ResendNotConfigured``), each with the row kept. Returns the
    inbox, for :func:`test`.
    """
    inbox = inboxes.inbox_of(suppression)
    if inbox is None:
        raise NotAnInbox
    testsend.spend(user)
    if setup.resend_is_selected():
        resend.remove_suppression(inbox.address)
    rows = EmailSuppression.objects.filter(pk=suppression.pk)
    record(rows)
    rows.delete()
    return inbox


def test(user: Any, inbox: inboxes.SuppressedInbox) -> None:
    """Step 5: send ``team.inbox_check`` to the lifted inbox as *user*'s
    test. A transport failure is raised, and is on the test's log row."""
    language = store_language()
    with translation.override(language):
        email_send.deliver_to(
            registry.get(CHECK_KEY),
            inbox,
            Recipient(address=inbox.address, language=language),
            test_by=user,
        )
