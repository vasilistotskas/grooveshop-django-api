"""How much gift-card value one staff member may create, in one step and in a
day: gift-card value is spendable money (``docs/order/invariants.md``)."""

from __future__ import annotations

import zlib
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.db.models import Sum
from django.utils import timezone

from core.store_settings import store_setting
from giftcard.enum import GiftCardTransactionKind
from giftcard.models import GiftCardTransaction
from tenant.enum import TenantMembershipRole
from tenant.membership import get_membership, is_platform_superuser
from tenant.staff_actors import staff_id


def issue_limit() -> Decimal:
    """The most a staff member may put on gift cards in one step
    (``GIFT_CARD_STAFF_ISSUE_LIMIT``, per store); ``0`` is no limit."""
    return Decimal(str(store_setting("GIFT_CARD_STAFF_ISSUE_LIMIT")))


def daily_limit() -> Decimal:
    """The most one staff member may put on gift cards in any rolling
    24 hours (``GIFT_CARD_STAFF_DAILY_LIMIT``, per store); ``0`` is no
    limit."""
    return Decimal(str(store_setting("GIFT_CARD_STAFF_DAILY_LIMIT")))


def lock_staff_issuing(user) -> None:
    """Serialise one staff member's gift-card issuing until the
    surrounding transaction ends.

    The daily total is read and the row that adds to it is written in
    one transaction, so two requests could each read the same total
    and both pass. A transaction-scoped advisory lock (released at
    COMMIT, never leaked to a pooled connection) makes the second wait
    and read the first's row. The key carries the schema because
    advisory locks are per database and every tenant shares one; the
    user is a platform identity with no tenant row to lock.
    """
    scope = f"{connection.schema_name}:giftcard_issue:{user.pk}"
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            [zlib.crc32(scope.encode())],
        )


def issued_by_in_last_day(user) -> Decimal:
    """What *user* put on gift cards in the last 24 hours: the cards
    they issued and the balance they added, across the admin add form
    and the balance adjustment. Removals do not offset it."""
    actor = staff_id(user)
    if actor is None:
        # Only staff rows carry an actor; nothing to sum for anyone else.
        return Decimal(0)
    total = GiftCardTransaction.objects.filter(
        created_by_id=actor,
        kind__in=(
            GiftCardTransactionKind.ISSUE,
            GiftCardTransactionKind.ADJUST,
        ),
        amount__gt=0,
        created_at__gte=timezone.now() - timedelta(hours=24),
    ).aggregate(total=Sum("amount"))["total"]
    return total or Decimal(0)


def exceeds_daily_limit(user, amount: Decimal) -> bool:
    """True when adding *amount* takes *user* past the daily limit.

    Call it with :func:`lock_staff_issuing` held, in the transaction
    that writes the row, or the total it reads can be stale.

    A user with no staff identity is always past it: the rows they
    write carry no actor, so their total could never be counted."""
    limit = daily_limit()
    if limit <= 0:
        return False
    if staff_id(user) is None:
        return True
    return issued_by_in_last_day(user) + amount > limit


def over_daily_limit(user, amount: Decimal) -> bool:
    """True when *amount* is above the daily limit and *user* may not
    issue it. Takes the per-user lock; call inside the transaction
    that writes the row."""
    lock_staff_issuing(user)
    return exceeds_daily_limit(user, amount) and not authorised_to_exceed_limit(
        user
    )


def authorised_to_exceed_limit(user) -> bool:
    """Whether *user* may put more than the staff limit on gift cards:
    a platform superuser, or the OWNER of this store. An admin or staff
    role may not: gift-card value is spendable money."""

    if is_platform_superuser(user):
        return True
    membership = get_membership(user)
    return (
        membership is not None and membership.role == TenantMembershipRole.OWNER
    )


def over_staff_limit(user, amount: Decimal) -> bool:
    """True when *amount* is above the limit and *user* may not issue
    it."""
    limit = issue_limit()
    return limit > 0 and amount > limit and not authorised_to_exceed_limit(user)
