"""Which rows are one customer's: their account's and their mailbox's.

Both signals are UNIONED, never chosen between. A guest checkout writes
``user=None, email=...``, and the account is set on that row only once an
account verifies the address (``order.guest_claim``): a guest order placed
after that, or one whose shopper never verified, keeps ``user=None``. A check
that looked only at ``user=`` once someone is signed in would not see their
own guest history, and one that looked only at the email of a guest would not
see the orders of the account that has that address.
"""

from __future__ import annotations

from django.db.models import Q

from core.utils.email import fold_mailbox


def customer_mailboxes(user, email: str | None) -> set[str]:
    """The addresses the customer is known by here, as ``fold_mailbox``
    compares them: *email* and, when signed in, the account's."""
    mailboxes = set()
    if user is not None and user.is_authenticated and user.email:
        mailboxes.add(fold_mailbox(user.email))
    if email:
        mailboxes.add(fold_mailbox(email))
    return mailboxes


def customer_q(user, email: str | None) -> Q | None:
    """Match the rows of a model with ``user`` and ``email`` fields that belong
    to this customer: the account's own, those that name one of
    :func:`customer_mailboxes`, and those of an account that has one.

    ``None`` when nobody is signed in and no address is known, so a caller
    takes its own "identity unknown" branch rather than matching everything.
    """
    predicate = Q()
    if user is not None and user.is_authenticated:
        predicate |= Q(user=user)
    for address in sorted(customer_mailboxes(user, email)):
        predicate |= Q(email__same_mailbox=address)
        predicate |= Q(user__email__same_mailbox=address)
    return predicate or None
