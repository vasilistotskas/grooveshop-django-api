"""A guest's orders join the account that proves it owns their address.

A guest order is stored with ``Order.user`` empty and the email it was
placed with. When an account later proves it owns that address, the orders
become the account's, as a guest's newsletter subscriptions do
(``user.services.subscription_claim.claim_guest_subscriptions``).
"""

from __future__ import annotations

import logging

from django.utils import timezone

from order.models.order import Order
from user.models.account import UserAccount

logger = logging.getLogger(__name__)


def claim_guest_orders(user: UserAccount, email: str) -> int:
    """Attach the guest orders placed with ``email`` to ``user``.

    Call ONLY once ``email`` is a verified address of ``user``: an order
    carries its buyer's name, address and phone, and an unverified address
    may belong to someone else. An order that has an account is never
    touched, so the address one account verified never moves another
    account's orders. The address is compared as mailboxes are, ASCII case
    aside (``core.utils.email.SameMailbox``).

    The orders of the current store only: the table is per store.
    Soft-deleted orders are attached too, as the data export and the
    erasure read them (``user.services.subject_records.subject_orders``): ownership
    follows the address, not whether staff hid the order.

    A link, nothing more. One ``UPDATE`` runs no ``save()`` and so sends no
    ``post_save``, ``order_created`` or status signal: no email, no
    notification, no loyalty points for an order already placed. The order
    keeps its ``uuid``, and ``updated_at`` moves because the order changed
    (the API filters on it).

    Returns the number of orders attached.
    """
    claimed = (
        Order.objects.all_with_deleted()
        .filter(user__isnull=True, email__same_mailbox=email)
        .update(user=user, updated_at=timezone.now())
    )
    if claimed:
        logger.info("Claimed %s guest order(s) for user %s", claimed, user.pk)
    return claimed
