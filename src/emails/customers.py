"""Who a store may write to without asking: the people who bought from it.

Law 3471/2006 art. 11(3) lets a store send marketing nobody asked for
(``MarketingBasis.EXISTING_CUSTOMER``) only to an address it was given in a
sale. An account alone is no sale. ``emails.send`` asks :func:`recipients_of`
before every send, so a type cannot be declared without the rule; a task that
walks the accounts narrows them with :func:`accounts_that_bought`, so it does
not try, and log a skip for, everybody who never did.

A purchase is ``OrderQuerySet.purchased``: paid or handed over, and neither
canceled nor given back.
"""

from __future__ import annotations

from collections.abc import Sequence

from django.db.models import Exists, OuterRef, QuerySet

from emails.optout import sent_without_consent
from emails.recipients import Recipient
from emails.types import EmailType
lazy from order.models.order import Order
lazy from user.models.account import UserAccount


def has_bought(address: str) -> bool:
    """Whether *address*, or the account that has it, holds a completed
    purchase. An order may name another address than its account's."""
    purchases = Order.objects.purchased()
    return (
        purchases.filter(email__same_mailbox=address).exists()
        or purchases.filter(user__email__same_mailbox=address).exists()
    )


def accounts_that_bought(
    accounts: QuerySet[UserAccount],
) -> QuerySet[UserAccount]:
    """Those of *accounts* whose address :func:`has_bought`."""
    purchases = Order.objects.purchased()
    return accounts.filter(
        Exists(purchases.filter(user=OuterRef("pk")))
        | Exists(purchases.filter(email__same_mailbox=OuterRef("email")))
    )


def recipients_of(
    email_type: EmailType, recipients: Sequence[Recipient]
) -> list[Recipient]:
    """Those of *recipients* the store can and may send *email_type* to: all
    that have an address, unless it is sent without consent. Then only who
    asked for this very mail (``Recipient.consented``) or has bought.

    Django sends nothing to a blank address and raises nothing, so such a mail
    would count as sent."""
    recipients = [each for each in recipients if each.address]
    if not sent_without_consent(email_type):
        return recipients
    return [
        each
        for each in recipients
        if each.consented or has_bought(each.address)
    ]
