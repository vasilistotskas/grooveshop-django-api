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

from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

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
class Facts:
    """The recorded facts of a purchase's money."""

    value: Decimal
    #: What orders took from the card, and gave back to it.
    spent: Decimal
    returned: Decimal
    #: Staff removals net of staff additions.
    removed: Decimal
    #: The provider's refunds of the payment, and what staff paid another way.
    refunded: Decimal
    paid_by_staff: Decimal
    #: What had been paid back when the standing statement was sent, or
    #: ``None`` when none stands.
    paid_before_statement: Decimal | None


def owed_amount(facts: Facts) -> Decimal:
    """What of a withdrawn purchase is still to be paid to the buyer.

    The value less what orders used and less what has been given back. A
    staff removal and a refund made before the statement can record the same
    money (staff take off the card what they refunded), so the larger of the
    two counts, not their sum. Money paid back after the statement is paid for
    it, and counts beside the removal (``docs/order/withdrawal.md`` §7.6)."""
    used = facts.spent - facts.returned
    paid = facts.refunded + facts.paid_by_staff
    before = (
        paid
        if facts.paid_before_statement is None
        else min(facts.paid_before_statement, paid)
    )
    given = max(facts.removed, before) + (paid - before)
    return max(ZERO, facts.value - used - given)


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
    def facts(purchase: GiftCardPurchase) -> Facts:
        """What is recorded of *purchase*'s money: its ledger and its
        refunds. An expiry is not a use, and the entries that empty a
        withdrawn card are not staff's removals."""
        totals = GiftCardTransaction.objects.filter(
            gift_card__purchase=purchase
        ).aggregate(
            spent=Sum("amount", filter=Q(kind=GiftCardTransactionKind.REDEEM)),
            returned=Sum(
                "amount", filter=Q(kind=GiftCardTransactionKind.REFUND_CREDIT)
            ),
            adjusted=Sum(
                "amount",
                filter=Q(
                    kind=GiftCardTransactionKind.ADJUST,
                    withdrawal__isnull=True,
                ),
            ),
        )
        return Facts(
            value=purchase.amount.amount,
            spent=-(totals["spent"] or ZERO),
            returned=totals["returned"] or ZERO,
            removed=max(ZERO, -(totals["adjusted"] or ZERO)),
            refunded=purchase.refunded_amount,
            paid_by_staff=purchase.refunded_by_staff,
            paid_before_statement=purchase.withdrawals.exclude(
                status=GiftCardWithdrawalStatus.REJECTED
            )
            .values_list("refunded_before", flat=True)
            .first(),
        )

    @classmethod
    def owed(cls, purchase: GiftCardPurchase) -> Decimal:
        """What the buyer is still to be paid: :func:`owed_amount` of the
        recorded facts, nothing once the payment is reversed."""
        if purchase.status != GiftCardPurchaseStatus.PAID:
            return ZERO
        return owed_amount(cls.facts(purchase))

    @staticmethod
    def paid_back(purchase: GiftCardPurchase) -> Decimal:
        """What has gone back to the buyer, by the provider or by staff."""
        return purchase.refunded_amount + purchase.refunded_by_staff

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
                    refunded_before=cls.paid_back(locked),
                    owed_at_submit=offer.refund,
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
        """Reject the statement: the card is as it was, what a closing had
        taken off it written back and its expiry moved on by the time it was
        blocked. Refused once money was refunded since the statement, which a
        rejection would leave on the card too."""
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
            or cls.paid_back(purchase) > locked.refunded_before
        ):
            raise GiftCardWithdrawalStatusError(
                _(
                    "Money was already refunded for this statement, so it "
                    "cannot be rejected."
                )
            )
        now = timezone.now()
        for card in cards:
            cls._write_back(locked, card)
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
        """Staff record that the buyer has been paid what is owed another
        way. Moves no money; the amount is recorded and the card emptied."""
        purchase, cards = cls._lock(withdrawal.purchase_id)
        locked = cls._submitted(withdrawal)
        purchase.refunded_by_staff += cls.owed(purchase)
        purchase.save(update_fields=["refunded_by_staff"])
        cls._close(locked, cards, OrderWithdrawalRefundedBy.STAFF)
        withdrawal.status = locked.status
        withdrawal.refunded_by = locked.refunded_by

    @classmethod
    @transaction.atomic
    def recheck(cls, purchase_id: int) -> None:
        """Bring the purchase's statement in line with the money: close it
        once nothing is owed after a refund (or the payment is reversed), and
        open it again when something is owed once more: value back on the
        card, or a refund that failed."""
        purchase, cards = cls._lock(purchase_id)
        statement = (
            GiftCardWithdrawal.objects.select_for_update()
            .filter(purchase=purchase)
            .exclude(status=GiftCardWithdrawalStatus.REJECTED)
            .first()
        )
        if statement is None:
            return
        owed = cls.owed(purchase)
        if statement.status == GiftCardWithdrawalStatus.SUBMITTED:
            if purchase.status != GiftCardPurchaseStatus.PAID or (
                owed <= 0
                and cls.paid_back(purchase) > statement.refunded_before
            ):
                cls._close(statement, cards, OrderWithdrawalRefundedBy.REFUNDS)
        elif owed > 0:
            statement.status = GiftCardWithdrawalStatus.SUBMITTED
            statement.refunded_by = ""
            statement.save(
                update_fields=["status", "refunded_by", "updated_at"]
            )
            cls._block(cards)
            tenant_celery.dispatch_on_commit(
                tasks.send_gift_card_withdrawal_alert_email,
                [statement.pk],
                {"reopened": True},
            )
            logger.warning(
                "Gift card withdrawal %s opened again: %s is owed on "
                "purchase %s",
                statement.pk,
                owed,
                purchase.pk,
            )

    @classmethod
    def recheck_after_commit(cls, purchase_id: int) -> None:
        """Queue :meth:`recheck` for after the caller's transaction. The
        caller holds card locks, which ``recheck`` must not wait for with the
        purchase's; a task, so a failed attempt is made again."""
        tenant_celery.dispatch_on_commit(
            tasks.recheck_gift_card_withdrawal, [purchase_id]
        )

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
        cards: list[GiftCard],
        refunded_by: str,
    ) -> None:
        """Close *statement* as refunded and empty its cards: the value left
        on them went back to the buyer."""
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
        statement.save(update_fields=["status", "refunded_by", "updated_at"])

    @staticmethod
    def _write_back(statement: GiftCardWithdrawal, card: GiftCard) -> None:
        """Return to *card* what closing *statement* took off it: after a
        refund that failed, the statement is open again and the card empty."""
        taken = card.transactions.filter(withdrawal=statement).aggregate(
            total=Sum("amount")
        )["total"]
        if taken is not None and taken < 0:
            GiftCardTransaction.objects.create(
                gift_card=card,
                kind=GiftCardTransactionKind.ADJUST,
                amount=-taken,
                withdrawal=statement,
                description=f"Withdrawal {statement.pk} rejected",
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
