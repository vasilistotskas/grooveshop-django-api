"""Withdrawing from a gift card purchase: who may, until when, what is owed,
and what blocks the card meanwhile.

The law: art. 9 and 11a of Directive 2011/83/EU (art. 3ζα ν. 2251/1994),
which name no exception for vouchers. The cases are the table of
``docs/order/withdrawal.md`` §7.6.

:class:`GiftCardWithdrawalService` is the one place these rules live. Nothing
here pays: staff refund the buyer in the payment provider's dashboard, and
the provider's notice closes the statement.

Locks are taken purchase first, then its cards in primary-key order. Order
creation locks cards only, so the two cannot wait for each other.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from django import db as django_db
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from django_tenants import utils as tenant_utils

from core.utils.email import is_same_mailbox
from giftcard.enum import (
    GiftCardPurchaseStatus,
    GiftCardStatus,
    GiftCardTransactionKind,
    GiftCardWithdrawalStatus,
)
from giftcard.models import (
    GiftCard,
    GiftCardPurchase,
    GiftCardTransaction,
    GiftCardWithdrawal,
)
from order.enum.withdrawal import OrderWithdrawalRefundedBy
from shipping.delivery import next_business_day
from tenant import celery as tenant_celery
from tenant.membership import is_store_staff
lazy from giftcard import tasks

logger = logging.getLogger(__name__)

ZERO = Decimal(0)


class GiftCardWithdrawalNotAvailable(Exception):
    """There is nothing this caller can withdraw from. One error for a wrong
    email, an unknown number and a period that is over, so the public form
    cannot be used to find purchases."""


class GiftCardWithdrawalStatusError(Exception):
    """A statement cannot move as asked."""

    def __init__(self, message: StrOrPromise) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True, slots=True)
class Offer:
    """What a purchase can still be withdrawn from."""

    purchase: GiftCardPurchase
    #: The last day a statement can be sent.
    deadline: date
    #: What would be refunded of the price now.
    refund: Decimal


class GiftCardWithdrawalService:
    # ── who ────────────────────────────────────────────────────────

    @staticmethod
    def find_by_email(purchase_id: int, email: str) -> GiftCardPurchase | None:
        """The purchase the public form names: its number and the buyer's
        email, for a purchase made signed out only. A signed-in buyer's is
        withdrawn signed in, as an account's order is."""
        purchase = GiftCardPurchase.objects.filter(pk=purchase_id).first()
        if (
            purchase is None
            or purchase.buyer_id is not None
            or not is_same_mailbox(email, purchase.buyer_email)
        ):
            return None
        return purchase

    @staticmethod
    def find_owned(purchase_id: int, user) -> GiftCardPurchase | None:
        """The signed-in buyer's own purchase. Staff are never "the buyer":
        their identity comes from another table."""
        purchase = GiftCardPurchase.objects.filter(pk=purchase_id).first()
        if (
            purchase is None
            or is_store_staff(user)
            or purchase.buyer_id is None
            or purchase.buyer_id != user.id
        ):
            return None
        return purchase

    # ── how much, until when ───────────────────────────────────────

    @staticmethod
    def unused_value(purchase: GiftCardPurchase) -> Decimal:
        """The price less the value the card was used for: what orders took
        less what they gave back, and what staff removed. An expiry is not a
        use, nor is the entry that empties a refunded card."""
        totals = GiftCardTransaction.objects.filter(
            gift_card__purchase=purchase
        ).aggregate(
            orders=Sum(
                "amount",
                filter=Q(
                    kind__in=(
                        GiftCardTransactionKind.REDEEM,
                        GiftCardTransactionKind.REFUND_CREDIT,
                    )
                ),
            ),
            removed=Sum(
                "amount",
                filter=Q(
                    kind=GiftCardTransactionKind.ADJUST,
                    amount__lt=0,
                    withdrawal__isnull=True,
                ),
            ),
        )
        price = purchase.amount.amount
        used = -((totals["orders"] or ZERO) + (totals["removed"] or ZERO))
        return min(price, max(ZERO, price - used))

    @classmethod
    def owed(cls, purchase: GiftCardPurchase) -> Decimal:
        """What of the unused value the provider has not refunded yet. A
        purchase whose payment was reversed owes nothing: all of it went
        back."""
        if purchase.status != GiftCardPurchaseStatus.PAID:
            return ZERO
        return max(ZERO, cls.unused_value(purchase) - purchase.refunded_amount)

    @classmethod
    def offer(
        cls, purchase: GiftCardPurchase, *, at: datetime | None = None
    ) -> Offer | None:
        """What can be withdrawn from *purchase* at *at* (now by default), or
        ``None``: not paid for, its period over, a statement already standing,
        or nothing left to refund.

        The period is the purchase's own, counted from the payment (the
        card's creation) and ending on the next working day, as an order's
        (``order.withdrawals.service``)."""
        if purchase.status != GiftCardPurchaseStatus.PAID:
            return None
        card = purchase.gift_cards.order_by("created_at", "pk").first()
        if card is None:
            return None
        deadline = next_business_day(
            timezone.localdate(card.created_at)
            + timedelta(days=purchase.withdrawal_period_days)
        )
        if timezone.localdate(at) > deadline:
            return None
        if purchase.withdrawals.exclude(
            status=GiftCardWithdrawalStatus.REJECTED
        ).exists():
            return None
        refund = cls.owed(purchase)
        if refund <= 0:
            return None
        return Offer(purchase=purchase, deadline=deadline, refund=refund)

    # ── the statement ──────────────────────────────────────────────

    @classmethod
    @transaction.atomic
    def submit(
        cls,
        purchase: GiftCardPurchase,
        *,
        key: UUID,
        full_name: str,
        reason: str = "",
    ) -> GiftCardWithdrawal:
        """Record the statement, block the card and queue the
        acknowledgement to the buyer and the alert to the store.

        *key* sent again returns the statement it first recorded and writes
        and sends nothing. Raises :class:`GiftCardWithdrawalNotAvailable`,
        having written nothing."""
        confirmed_at = timezone.now()
        locked, cards = cls._lock(purchase.pk)
        recorded = GiftCardWithdrawal.objects.filter(uuid=key).first()
        if recorded is not None:
            if recorded.purchase_id != locked.pk:
                raise GiftCardWithdrawalNotAvailable
            return recorded
        offer = cls.offer(locked, at=confirmed_at)
        if offer is None:
            raise GiftCardWithdrawalNotAvailable
        try:
            with transaction.atomic():
                withdrawal = GiftCardWithdrawal.objects.create(
                    uuid=key,
                    purchase=locked,
                    full_name=full_name,
                    email=locked.buyer_email,
                    reason=reason,
                    submitted_at=confirmed_at,
                    card_was_active=any(
                        card.status == GiftCardStatus.ACTIVE for card in cards
                    ),
                    refunded_before=locked.refunded_amount,
                    unused_at_submit=cls.unused_value(locked),
                )
        except IntegrityError:
            # The other purchase's lock is another: its key won.
            if GiftCardWithdrawal.objects.filter(uuid=key).exists():
                raise GiftCardWithdrawalNotAvailable from None
            raise
        cls._block(cards)
        tenant_celery.dispatch_on_commit(
            tasks.send_gift_card_withdrawal_received_email, [withdrawal.pk]
        )
        tenant_celery.dispatch_on_commit(
            tasks.send_gift_card_withdrawal_alert_email, [withdrawal.pk]
        )
        logger.info(
            "Gift card withdrawal %s submitted for purchase %s",
            withdrawal.pk,
            locked.pk,
        )
        return withdrawal

    # ── what staff and refunds do with it ──────────────────────────

    @classmethod
    @transaction.atomic
    def reject(cls, withdrawal: GiftCardWithdrawal, note: str) -> None:
        """Reject the statement: the card is as it was, its expiry moved on
        by the time it was blocked. Refused once money was refunded since the
        statement, which a rejection would leave on the card too."""
        purchase, cards = cls._lock(withdrawal.purchase_id)
        locked = cls._submitted(withdrawal)
        if locked.personal_data_erased_at is not None and note:
            raise GiftCardWithdrawalStatusError(
                _(
                    "The buyer's personal data was erased, so the statement "
                    "can no longer take a note."
                )
            )
        if (
            purchase.status != GiftCardPurchaseStatus.PAID
            or purchase.refunded_amount > locked.refunded_before
        ):
            raise GiftCardWithdrawalStatusError(
                _(
                    "Money was already refunded for this statement, so it "
                    "cannot be rejected."
                )
            )
        now = timezone.now()
        for card in cards:
            fields = []
            if locked.card_was_active:
                card.status = GiftCardStatus.ACTIVE
                fields.append("status")
            if card.expires_at is not None:
                card.expires_at += now - locked.submitted_at
                fields.append("expires_at")
            if fields:
                card.save(update_fields=fields)
            cls._deliver_if_due(card, now)
        locked.status = GiftCardWithdrawalStatus.REJECTED
        locked.staff_note = note
        locked.save(update_fields=["status", "staff_note", "updated_at"])
        withdrawal.status = locked.status
        withdrawal.staff_note = locked.staff_note

    @classmethod
    @transaction.atomic
    def mark_refunded(cls, withdrawal: GiftCardWithdrawal) -> None:
        """Staff record that the buyer has been paid back another way. Moves
        no money; the card is emptied."""
        purchase, cards = cls._lock(withdrawal.purchase_id)
        locked = cls._submitted(withdrawal)
        cls._close(locked, purchase, cards, OrderWithdrawalRefundedBy.STAFF)
        withdrawal.status = locked.status
        withdrawal.refunded_by = locked.refunded_by

    @classmethod
    @transaction.atomic
    def recheck(cls, purchase_id: int) -> None:
        """Bring the purchase's statement in line with the money: close it
        once the provider has refunded what is owed (or reversed the whole
        payment), and open it again when value has come back to the card
        since."""
        purchase, cards = cls._lock(purchase_id)
        statement = (
            GiftCardWithdrawal.objects.select_for_update()
            .filter(purchase=purchase)
            .exclude(status=GiftCardWithdrawalStatus.REJECTED)
            .first()
        )
        if statement is None:
            return
        reversed_ = purchase.status != GiftCardPurchaseStatus.PAID
        if statement.status == GiftCardWithdrawalStatus.SUBMITTED:
            refunded_since = (
                purchase.refunded_amount > statement.refunded_before
                and purchase.refunded_amount >= cls.unused_value(purchase)
            )
            if reversed_ or refunded_since:
                cls._close(
                    statement,
                    purchase,
                    cards,
                    OrderWithdrawalRefundedBy.REFUNDS,
                )
        elif (
            not reversed_
            and statement.settled_unused is not None
            and cls.unused_value(purchase) > statement.settled_unused
        ):
            statement.status = GiftCardWithdrawalStatus.SUBMITTED
            statement.refunded_by = ""
            statement.settled_unused = None
            statement.save(
                update_fields=[
                    "status",
                    "refunded_by",
                    "settled_unused",
                    "updated_at",
                ]
            )
            cls._block(cards)
            tenant_celery.dispatch_on_commit(
                tasks.send_gift_card_withdrawal_alert_email,
                [statement.pk],
                {"reopened": True},
            )
            logger.warning(
                "Gift card withdrawal %s opened again: value returned to the "
                "card of purchase %s",
                statement.pk,
                purchase.pk,
            )

    @classmethod
    def recheck_after_commit(cls, purchase_id: int) -> None:
        """:meth:`recheck` once the caller's transaction has committed, in one
        of its own, in the store's schema. The caller holds card locks, which
        ``recheck`` must not wait for with the purchase's."""
        schema_name = django_db.connection.schema_name

        def recheck() -> None:
            with tenant_utils.schema_context(schema_name):
                cls.recheck(purchase_id)

        transaction.on_commit(recheck, robust=True)

    # ── internals ──────────────────────────────────────────────────

    @staticmethod
    def _lock(
        purchase_id: int,
    ) -> tuple[GiftCardPurchase, list[GiftCard]]:
        purchase = GiftCardPurchase.objects.select_for_update().get(
            pk=purchase_id
        )
        cards = list(
            GiftCard.objects.select_for_update()
            .filter(purchase=purchase)
            .order_by("pk")
        )
        return purchase, cards

    @staticmethod
    def _submitted(withdrawal: GiftCardWithdrawal) -> GiftCardWithdrawal:
        locked = GiftCardWithdrawal.objects.select_for_update().get(
            pk=withdrawal.pk
        )
        if locked.status != GiftCardWithdrawalStatus.SUBMITTED:
            raise GiftCardWithdrawalStatusError(
                _("This statement is already closed.")
            )
        return locked

    @staticmethod
    def _block(cards: list[GiftCard]) -> None:
        for card in cards:
            if card.status != GiftCardStatus.DISABLED:
                card.status = GiftCardStatus.DISABLED
                card.save(update_fields=["status"])

    @classmethod
    def _close(
        cls,
        statement: GiftCardWithdrawal,
        purchase: GiftCardPurchase,
        cards: list[GiftCard],
        refunded_by: str,
    ) -> None:
        """Close *statement* as refunded and empty its cards: the value left
        on them went back to the buyer."""
        statement.settled_unused = (
            purchase.amount.amount
            if purchase.status != GiftCardPurchaseStatus.PAID
            else cls.unused_value(purchase)
        )
        cls._block(cards)
        for card in cards:
            balance = card.balance.amount
            if balance > 0:
                GiftCardTransaction.objects.create(
                    gift_card=card,
                    kind=GiftCardTransactionKind.ADJUST,
                    amount=-balance,
                    withdrawal=statement,
                    description=f"Withdrawal {statement.pk} refunded",
                )
        statement.status = GiftCardWithdrawalStatus.REFUNDED
        statement.refunded_by = refunded_by
        statement.save(
            update_fields=[
                "status",
                "refunded_by",
                "settled_unused",
                "updated_at",
            ]
        )

    @staticmethod
    def _deliver_if_due(card: GiftCard, now: datetime) -> None:
        """Send a card the block kept from its recipient; a later
        ``deliver_at`` is the daily sweep's."""
        if (
            card.status == GiftCardStatus.ACTIVE
            and card.delivered_at is None
            and card.recipient_email
            and (card.deliver_at is None or card.deliver_at <= now)
        ):
            tenant_celery.dispatch_on_commit(
                tasks.deliver_gift_card_email, [card.pk]
            )
