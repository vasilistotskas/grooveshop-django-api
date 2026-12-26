"""Objecting to being chosen for a newsletter campaign by one's purchases.

The one writer of ``NEWSLETTER_BY_PURCHASES`` (``emails.models``): staff record
an objection that arrived by email or phone from the customer's page or the
newsletter subscriber's page, and a customer switches the same preference on
or off in their own account settings. It never touches
``marketing_opted_out_at`` or any topic subscription.
"""

from __future__ import annotations

from collections.abc import Iterable

from django.db import transaction

from emails import optout
from emails.models import NEWSLETTER_BY_PURCHASES, EmailOptOut
from user.models.account import UserAccount


def lock_account(account_pk: int) -> UserAccount | None:
    """The account as it is now, its row locked until the transaction ends;
    ``None`` when it was deleted.

    Every writer that touches an account and its address's opt-outs, or its
    data exports (the request, the task and the erasure), takes the account
    first. ``no_key``: a transaction that wrote a row which only refers to
    the account (an order, a history line) can still commit, and it may hold
    what this one asks for next.
    """
    return (
        UserAccount.objects.select_for_update(no_key=True)
        .filter(pk=account_pk)
        .first()
    )


def locked_opt_outs(hashed: str) -> list[EmailOptOut]:
    """Every opt-out of the address, locked, in the one order every writer of
    several of them takes."""
    return list(
        EmailOptOut.objects.select_for_update()
        .filter(address_hash=hashed)
        .order_by("pk")
    )


def set_except_types(row: EmailOptOut, except_types: Iterable[str]) -> None:
    row.except_types = sorted(except_types)
    row.save(update_fields=["except_types", "updated_at"])


def allow_choosing_by_purchases(hashed: str) -> None:
    """Lift the objection to choosing newsletters by purchases, leaving every
    other refusal as it is."""
    for row in locked_opt_outs(hashed):
        if not optout.stops_choosing_by_purchases(row):
            continue
        if row.type_key == NEWSLETTER_BY_PURCHASES:
            row.delete()
        else:
            set_except_types(row, {*row.except_types, NEWSLETTER_BY_PURCHASES})


def decline_choosing_by_purchases(hashed: str) -> None:
    """Record the customer's objection to choosing newsletters by purchases
    from their own preferences."""
    rows = locked_opt_outs(hashed)
    for row in rows:
        if NEWSLETTER_BY_PURCHASES in row.except_types:
            set_except_types(
                row, {*row.except_types} - {NEWSLETTER_BY_PURCHASES}
            )
    if not any(optout.stops_choosing_by_purchases(row) for row in rows):
        optout.opt_out_hashed(
            hashed, NEWSLETTER_BY_PURCHASES, source=EmailOptOut.Source.ACCOUNT
        )


def object_to_choosing_by_purchases(
    address: str,
    *,
    account_pk: int | None,
    source: EmailOptOut.Source,
) -> bool:
    """Record that the person at *address* objects to being chosen for a
    newsletter campaign by their purchases: the one writer for staff.

    Locks the account first when *account_pk* is given and uses the address it
    holds once locked. Does not touch ``marketing_opted_out_at`` or any topic
    subscription, so the newsletter itself and other emails go on.

    Returns True when this call recorded the objection, False when the address
    already objected (the earlier record stands), the address is empty, or the
    account no longer exists.
    """
    with transaction.atomic():
        if account_pk is not None:
            account = lock_account(account_pk)
            if account is None:
                return False
            address = account.email
        if not address:
            return False
        hashed = optout.address_hash(address)
        rows = locked_opt_outs(hashed)
        if any(optout.stops_choosing_by_purchases(row) for row in rows):
            return False
        for row in rows:
            if NEWSLETTER_BY_PURCHASES in row.except_types:
                set_except_types(
                    row, {*row.except_types} - {NEWSLETTER_BY_PURCHASES}
                )
        optout.opt_out_hashed(hashed, NEWSLETTER_BY_PURCHASES, source=source)
        return True
