"""The store's test of one of its alert addresses (django#1130).

Offered on the store profile for an inbox no hold for every email
suppresses (``inboxes.unheld``): once the platform took a suppressed address
off the provider's list, or for an address the store just set, the store
sends ``team.inbox_check`` to it, as the staff member's test, through the
transport its alerts use (``send.deliver_to`` with ``test_by``: the log row
records who sent it). What can follow:

* the address bounces later: the provider's event suppresses it, as any
  bounce does (``emails.events``);
* the mail server refuses the address itself for good at once
  (``core.retry.is_recipient_refused``: an SMTP 5xx for the recipient): no
  event will follow, so the hold is written here, for every email and held
  by no provider (``EmailSuppression.Team.NONE``), as the event of a bounce would
  write it (``suppression.hold``), and the store and the platform are told
  as for any new hold;
* our own credentials are refused (``core.retry.is_sending_credentials_refused``:
  SMTP authentication, an HTTP 401 or 403) or the provider is not set up:
  that is the platform's sending setup, not the address, and nothing is
  held;
* any other failure says nothing of the address either.
"""

from __future__ import annotations

import logging
import uuid
from enum import StrEnum
from typing import Any

from django.utils import timezone, translation

from core.retry import is_recipient_refused, is_sending_credentials_refused
from core.utils.i18n import store_language
from emails import optout, suppression
from emails import send as email_send
from emails.emails import CHECK_KEY
from emails.inboxes import StoreInbox
from emails.models import EmailLog, EmailSuppression
from emails.recipients import Recipient
from emails.registry import registry
from emails.resend import ResendNotConfigured

logger = logging.getLogger(__name__)


class Outcome(StrEnum):
    SENT = "sent"
    #: A hold for every email was written since the page was shown: nothing
    #: was sent.
    HELD = "held"
    #: The mail server refused the address for good: it is held now.
    REFUSED = "refused"
    #: Our sending credentials or setup were refused: nothing is held.
    SENDING_SETUP = "sending_setup"
    FAILED = "failed"


def send(user: Any, inbox: StoreInbox) -> Outcome:
    """Send ``team.inbox_check`` to *inbox* as *user*'s test, unless a hold
    for every email suppresses it. The caller spends the test allowance."""
    email_type = registry.get(CHECK_KEY)
    if suppression.blocking(inbox.address, email_type) is not None:
        return Outcome.HELD
    language = store_language()
    # This test's own row: another staff member's test of the address, at
    # the same time, writes a row of its own.
    ref = uuid.uuid4()
    try:
        with translation.override(language):
            email_send.deliver_to(
                email_type,
                inbox,
                Recipient(address=inbox.address, language=language),
                test_by=user,
                ref=ref,
            )
    except Exception as error:
        # ``deliver_to`` logged it by class and code and wrote the reason
        # on the test's row; nothing here holds the address.
        if is_recipient_refused(error):
            _hold(inbox, ref)
            return Outcome.REFUSED
        if is_sending_credentials_refused(error) or isinstance(
            error, ResendNotConfigured
        ):
            return Outcome.SENDING_SETUP
        return Outcome.FAILED
    return Outcome.SENT


def _hold(inbox: StoreInbox, ref: uuid.UUID) -> None:
    """Hold the refused address for every email, held by no provider, from
    the test's own failed row (*ref*; none when the row could not be
    written)."""
    key = optout.address_hash(inbox.address)
    refused = EmailLog.objects.filter(uuid=ref).first()
    suppression.hold(
        key,
        inbox.masked,
        source_log=refused,
        reason=EmailSuppression.Reason.HARD_BOUNCE,
        scope=EmailSuppression.Scope.ALL,
        team=EmailSuppression.Team.NONE,
        occurred_at=timezone.now(),
    )
