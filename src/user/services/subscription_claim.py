"""What happens to a mailbox's guest subscriptions when an account proves the
address: its rows and the account's merge into one per topic."""

from __future__ import annotations

import logging

from django.db import transaction

from user.models.account import UserAccount
from user.models.subscription import UserSubscription

logger = logging.getLogger(__name__)

Status = UserSubscription.SubscriptionStatus


def _guest_row_stays(
    guest: UserSubscription, account_row: UserSubscription
) -> bool:
    """Whether the guest's row is the one kept of two rows of one mailbox and
    topic. Of an ACTIVE and an UNSUBSCRIBED one the later decision stays: an
    unsubscribe is not undone by an older consent. Otherwise an ACTIVE row
    wins, else the account's."""
    if guest.status == account_row.status == Status.ACTIVE:
        # The confirmed one is the proof of consent.
        return (
            guest.confirmed_at is not None and account_row.confirmed_at is None
        )
    if {guest.status, account_row.status} != {
        Status.ACTIVE,
        Status.UNSUBSCRIBED,
    }:
        return (
            guest.status == Status.ACTIVE
            and account_row.status != Status.ACTIVE
        )
    active, ended = (
        (guest, account_row)
        if guest.status == Status.ACTIVE
        else (account_row, guest)
    )
    # A topic that needs no confirmation records none: the sign-up is it.
    consented_at = active.confirmed_at or (
        None if active.topic.requires_confirmation else active.subscribed_at
    )
    renewed = (
        consented_at is not None
        and ended.unsubscribed_at is not None
        and consented_at > ended.unsubscribed_at
    )
    return (active if renewed else ended) is guest


def claim_guest_subscriptions(user: UserAccount, email: str) -> int:
    """Attach the guest subscriptions made with ``email`` to ``user``.

    Call ONLY once ``email`` is a verified address of ``user``: a guest
    row carries its subscriber's consent record, and an unverified
    address may belong to someone else. Where the account already has a
    row for the same topic, one of the two stays (``_guest_row_stays``)
    and the other is deleted.

    Returns the number of guest rows attached.
    """
    claimed = 0
    with transaction.atomic():
        guests = UserSubscription.objects.select_for_update().filter(
            user__isnull=True, email__same_mailbox=email
        )
        for guest in guests:
            existing = (
                UserSubscription.objects.select_for_update()
                .filter(user=user, topic_id=guest.topic_id)
                .first()
            )
            if existing is not None:
                if _guest_row_stays(guest, existing):
                    existing.delete()
                else:
                    # The kept row answers the links of the deleted one.
                    uuid = guest.uuid
                    guest.delete()
                    existing.uuid = uuid
                    existing.save(update_fields=["uuid", "updated_at"])
                    continue
            guest.user = user
            guest.save(update_fields=["user", "updated_at"])
            claimed += 1
    if claimed:
        logger.info(
            "Claimed %s guest subscription(s) for user %s", claimed, user.pk
        )
    return claimed
