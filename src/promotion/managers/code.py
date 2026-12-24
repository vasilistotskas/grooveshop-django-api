from __future__ import annotations

from collections.abc import Iterable
from typing import Self

from django.db.models import Q

from core.managers import OptimizedManager, OptimizedQuerySet


class PromotionCodeQuerySet(OptimizedQuerySet):
    def of_account(self, user, verified_emails: Iterable[str]) -> Self:
        """The personal codes of an account: those assigned to it, and those
        bound to one of its verified addresses alone."""
        theirs = Q(assigned_to=user)
        for email in verified_emails:
            theirs |= Q(
                assigned_to__isnull=True, assigned_to_email__same_mailbox=email
            )
        return self.filter(theirs)


class PromotionCodeManager(OptimizedManager):
    queryset_class = PromotionCodeQuerySet

    def get_queryset(self) -> PromotionCodeQuerySet:
        return PromotionCodeQuerySet(self.model, using=self._db)

    def of_account(
        self, user, verified_emails: Iterable[str]
    ) -> PromotionCodeQuerySet:
        return self.get_queryset().of_account(user, verified_emails)
