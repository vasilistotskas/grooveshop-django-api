from __future__ import annotations

from collections.abc import Iterable
from typing import Self

from django.db.models import Count, F, Q

from core.managers import OptimizedManager, OptimizedQuerySet
from promotion.managers.redemption import counted_redemption_q


def publishable_code_q() -> Q:
    """Codes a shopper may be shown (before checking remaining uses).

    Excludes personal coupons (assigned to a user or an email), those whose
    owner deleted their account, and single-use codes. The ``usage_limit=1``
    exclusion is about the MECHANIC, not the remaining count: the field's own
    help text says "1 for single-use bulk codes", i.e. codes minted in bulk
    and handed out individually by email or print. Publishing any of those on
    a crawlable page is wrong whether or not it has been redeemed yet.
    A promotion-level ``usage_limit_total=1`` is the opposite case — a
    genuine first-come-first-served offer — and stays listed until it is
    actually taken, which ``PromotionQuerySet.publicly_listable`` handles.

    ``usage_limit`` is compared as ``IS NULL OR > 1`` rather than
    ``~Q(usage_limit=1)`` on purpose: a negated equality is not NULL-safe in
    SQL, and unlimited codes (the common case) carry NULL, so the tidier-
    looking form would exclude exactly the codes most worth advertising.
    """
    return Q(
        is_active=True,
        assigned_to__isnull=True,
        assigned_to_email="",
        owner_deleted=False,
    ) & (Q(usage_limit__isnull=True) | Q(usage_limit__gt=1))


class PromotionCodeQuerySet(OptimizedQuerySet):
    def publishable(self) -> Self:
        """Codes a shopper may be told about, with uses left.

        Counts uses with ``counted_redemption_q``, matching
        ``promotion.engine.eligibility.check_eligibility`` so no discovery
        surface advertises a code checkout would refuse with
        ``USAGE_LIMIT_REACHED``.
        """
        return (
            self.filter(publishable_code_q())
            .annotate(
                redemption_count=Count(
                    "redemptions",
                    filter=counted_redemption_q("redemptions__"),
                    distinct=True,
                )
            )
            .filter(
                # Written as an inclusive filter rather than exclude():
                # exclude() on a nullable annotation comparison drops
                # the unlimited rows too.
                Q(usage_limit__isnull=True)
                | Q(redemption_count__lt=F("usage_limit"))
            )
        )

    def of_account(self, user, verified_emails: Iterable[str]) -> Self:
        """The personal codes of an account: those assigned to it, and those
        bound to one of its verified addresses alone."""
        theirs = Q(assigned_to=user)
        for email in verified_emails:
            theirs |= Q(
                assigned_to__isnull=True, assigned_to_email__same_mailbox=email
            )
        return self.filter(theirs)

    def of_others_naming(self, user, verified_emails: Iterable[str]) -> Self:
        """The codes assigned to another account that also name one of this
        account's verified addresses."""
        named = Q()
        for email in verified_emails:
            named |= Q(assigned_to_email__same_mailbox=email)
        if not named:
            return self.none()
        return self.filter(named, assigned_to__isnull=False).exclude(
            assigned_to=user
        )


class PromotionCodeManager(OptimizedManager):
    queryset_class = PromotionCodeQuerySet

    def get_queryset(self) -> PromotionCodeQuerySet:
        return PromotionCodeQuerySet(self.model, using=self._db)

    def publishable(self) -> PromotionCodeQuerySet:
        return self.get_queryset().publishable()

    def of_account(
        self, user, verified_emails: Iterable[str]
    ) -> PromotionCodeQuerySet:
        return self.get_queryset().of_account(user, verified_emails)

    def of_others_naming(
        self, user, verified_emails: Iterable[str]
    ) -> PromotionCodeQuerySet:
        return self.get_queryset().of_others_naming(user, verified_emails)
