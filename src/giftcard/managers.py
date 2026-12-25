from __future__ import annotations

from typing import Self

from django.db.models import Q, Sum
from django.utils import timezone

from core.managers import OptimizedManager, OptimizedQuerySet
from giftcard.enum import (
    GiftCardDisputeStatus,
    GiftCardSource,
    GiftCardStatus,
)


class GiftCardQuerySet(OptimizedQuerySet):
    def mailable(self) -> Self:
        """The cards whose code may be mailed to their recipient.

        Never one that pays for nothing: blocked, expired or empty (spent by
        whoever the buyer gave the code to, or voided with its payment). Nor
        one whose payment is in dispute: what is spent from it is the store's
        loss if the dispute is lost.
        """
        return (
            self.filter(
                Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
                status=GiftCardStatus.ACTIVE,
            )
            .exclude(recipient_email="")
            .exclude(purchase__dispute_status=GiftCardDisputeStatus.OPEN)
            .annotate(ledger_total=Sum("transactions__amount"))
            .filter(ledger_total__gt=0)
        )

    def due_for_delivery(self) -> Self:
        """The mailable cards whose recipient should have them by now and
        does not.

        A bought card is due from its payment, or from its delivery date
        when the buyer chose one, until it is sent, however many attempts
        came to nothing. A card staff issued is due only when they gave it a
        delivery date: without one, not sending it is their choice.
        """
        return self.mailable().filter(
            Q(deliver_at__lte=timezone.now())
            | Q(deliver_at__isnull=True, source=GiftCardSource.PURCHASE),
            delivered_at__isnull=True,
        )


class GiftCardManager(OptimizedManager):
    queryset_class = GiftCardQuerySet
