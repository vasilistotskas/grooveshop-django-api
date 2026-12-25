"""Gift-card issuing, redemption and purchase completion.

Mirrors ``LoyaltyService`` mechanics: row locks + an append-only
ledger + at-most-one REDEEM per (card, order). Redemption happens at
ORDER CREATION only (no cart-stage reservation state machine) and is
applied LAST in the value flow — after promotions and loyalty — because
it is payment, not discount.
"""

from __future__ import annotations

import logging
import zlib
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import DurationField, F, Q, Sum
from django.db.models.expressions import RawSQL
from django.utils import formats, timezone
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from core.store_settings import store_setting
from core.utils.codes import random_code
from emails import send
from giftcard.emails import GiftCardReversal, GiftCardReversalReason
from giftcard.enum import (
    GiftCardDisputeStatus,
    GiftCardPurchaseStatus,
    GiftCardSource,
    GiftCardStatus,
    GiftCardTransactionKind,
)
from giftcard.models import (
    GiftCard,
    GiftCardPause,
    GiftCardPurchase,
    GiftCardTransaction,
)
from giftcard.withdrawals import GiftCardWithdrawalService
from tenant.celery import dispatch_on_commit
from tenant.enum import TenantMembershipRole
from tenant.membership import (
    get_membership,
    is_platform_superuser,
    tenant_plan_allows,
)
from tenant.staff_actors import staff_id
lazy from giftcard import tasks

logger = logging.getLogger(__name__)

MAX_CARDS_PER_ORDER = 3

# Stripe's minimum charge for EUR. When gift cards cover all but less
# than this, the redemption is trimmed so the provider still has a
# chargeable remainder (the sliver stays on the card).
MIN_PROVIDER_CHARGE = Decimal("0.50")

# The delivery sweep is daily: a card goes out at most this long after its
# delivery date.
DELIVERY_SWEEP_INTERVAL = timedelta(days=1)


class GiftCardError(ValidationError):
    """A gift-card operation was refused; ``reason`` is machine-readable."""

    def __init__(self, reason: str, message):
        self.reason = reason
        super().__init__(str(message))


@dataclass
class RedemptionPlan:
    """What a set of codes can contribute against an amount due."""

    amount: Money
    per_card: list[tuple[GiftCard, Decimal]]


class GiftCardService:
    @classmethod
    def is_enabled(cls) -> bool:
        """Plan AND merchant toggle — both must hold.

        The plan half is checked HERE rather than only on the gift-card
        endpoints because order create runs with no permission classes
        (public action, for guest checkout), so redemption bypassed the
        endpoint gate entirely. See tenant.membership.tenant_plan_allows.
        """

        if not tenant_plan_allows("gift_cards_enabled"):
            return False
        return bool(store_setting("GIFT_CARDS_ENABLED"))

    # ── issuing ────────────────────────────────────────────────────

    @classmethod
    def generate_code(cls) -> str:
        while True:
            groups = [random_code(4) for _ in range(3)]
            code = f"GC-{groups[0]}-{groups[1]}-{groups[2]}"
            if not GiftCard.objects.filter(code=code).exists():
                return code

    @classmethod
    def default_expiry(cls):
        days = int(store_setting("GIFT_CARD_VALIDITY_DAYS") or 0)
        if days <= 0:
            return None
        return timezone.now() + timedelta(days=days)

    @staticmethod
    def validate_delivery_date(
        deliver_at: datetime | None, expires_at: datetime | None
    ) -> None:
        """Refuse a delivery date the card would not live to see: the daily
        sweep that sends it could come after it expired."""
        if deliver_at is None or expires_at is None:
            return
        latest = expires_at - DELIVERY_SWEEP_INTERVAL
        if deliver_at > latest:
            raise GiftCardError(
                "gift_card_delivery_after_expiry",
                _(
                    "The gift card would expire before it is delivered. "
                    "Choose a delivery date up to %(latest)s."
                )
                % {
                    "latest": formats.date_format(
                        timezone.localtime(latest), "SHORT_DATETIME_FORMAT"
                    )
                },
            )

    @staticmethod
    def staff_issue_limit() -> Decimal:
        """The most a staff member may put on gift cards in one step
        (``GIFT_CARD_STAFF_ISSUE_LIMIT``, per store); ``0`` is no limit."""
        return Decimal(str(store_setting("GIFT_CARD_STAFF_ISSUE_LIMIT")))

    @staticmethod
    def staff_daily_limit() -> Decimal:
        """The most one staff member may put on gift cards in any rolling
        24 hours (``GIFT_CARD_STAFF_DAILY_LIMIT``, per store); ``0`` is no
        limit."""
        return Decimal(str(store_setting("GIFT_CARD_STAFF_DAILY_LIMIT")))

    @staticmethod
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

    @classmethod
    def issued_by_in_last_day(cls, user) -> Decimal:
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

    @classmethod
    def exceeds_daily_limit(cls, user, amount: Decimal) -> bool:
        """True when adding *amount* takes *user* past the daily limit.

        Call it with :meth:`lock_staff_issuing` held, in the transaction
        that writes the row, or the total it reads can be stale.

        A user with no staff identity is always past it: the rows they
        write carry no actor, so their total could never be counted."""
        limit = cls.staff_daily_limit()
        if limit <= 0:
            return False
        if staff_id(user) is None:
            return True
        return cls.issued_by_in_last_day(user) + amount > limit

    @classmethod
    def over_daily_limit(cls, user, amount: Decimal) -> bool:
        """True when *amount* is above the daily limit and *user* may not
        issue it. Takes the per-user lock; call inside the transaction
        that writes the row."""
        cls.lock_staff_issuing(user)
        return cls.exceeds_daily_limit(
            user, amount
        ) and not cls.authorised_to_exceed_limit(user)

    @classmethod
    def authorised_to_exceed_limit(cls, user) -> bool:
        """Whether *user* may put more than the staff limit on gift cards:
        a platform superuser, or the OWNER of this store. An admin or staff
        role may not: gift-card value is spendable money."""

        if is_platform_superuser(user):
            return True
        membership = get_membership(user)
        return (
            membership is not None
            and membership.role == TenantMembershipRole.OWNER
        )

    @classmethod
    def over_staff_limit(cls, user, amount: Decimal) -> bool:
        """True when *amount* is above the limit and *user* may not issue
        it."""
        limit = cls.staff_issue_limit()
        return (
            limit > 0
            and amount > limit
            and not cls.authorised_to_exceed_limit(user)
        )

    @classmethod
    def issue(
        cls,
        amount: Money,
        *,
        source: str = GiftCardSource.ADMIN,
        issued_to=None,
        recipient_email: str = "",
        recipient_name: str = "",
        sender_name: str = "",
        message: str = "",
        deliver_at=None,
        expires_at=None,
        purchase: GiftCardPurchase | None = None,
        created_by=None,
        description: str = "",
    ) -> GiftCard:
        if amount.amount <= 0:
            raise GiftCardError(
                "gift_card_invalid_amount",
                _("Gift card value must be positive."),
            )
        card = GiftCard.objects.create(
            code=cls.generate_code(),
            initial_value=amount,
            source=source,
            issued_to=issued_to,
            recipient_email=recipient_email,
            recipient_name=recipient_name,
            sender_name=sender_name,
            message=message,
            deliver_at=deliver_at,
            expires_at=(
                expires_at if expires_at is not None else cls.default_expiry()
            ),
            purchase=purchase,
        )
        GiftCardTransaction.objects.create(
            gift_card=card,
            kind=GiftCardTransactionKind.ISSUE,
            amount=Decimal(amount.amount),
            created_by=created_by,
            description=description or "Issued",
        )
        return card

    # ── redemption ─────────────────────────────────────────────────

    @staticmethod
    def _normalized(codes) -> list[str]:
        stripped = [(code or "").strip().upper() for code in codes or ()]
        return [code for code in stripped if code]

    @classmethod
    def _lock_cards(cls, codes, *, without: Collection[int]) -> None:
        """Lock the cards *codes* name and the ones the orders *without*
        were paid with, in one statement, in primary-key order.

        A creation spends the first and gives the second their money back
        (``credit_refund``) in one transaction. Locked in two steps, two
        carts whose cards cross (each order spends the card the other cart
        types now) waited for each other.
        """
        list(
            GiftCard.objects.select_for_update()
            .filter(
                Q(code__in=cls._normalized(codes))
                | Q(
                    pk__in=GiftCardTransaction.objects.filter(
                        order_id__in=without,
                        kind=GiftCardTransactionKind.REDEEM,
                    ).values("gift_card_id")
                )
            )
            .order_by("pk")
            .values_list("pk", flat=True)
        )

    @classmethod
    def _load_cards(cls, codes):
        normalized = cls._normalized(codes)
        if not normalized:
            return []
        if len(normalized) > MAX_CARDS_PER_ORDER:
            raise GiftCardError(
                "gift_card_too_many",
                _("At most %(max)d gift cards per order.")
                % {"max": MAX_CARDS_PER_ORDER},
            )
        cards = {
            card.code: card
            for card in GiftCard.objects.filter(code__in=normalized)
        }
        missing = [code for code in normalized if code not in cards]
        if missing:
            raise GiftCardError(
                "gift_card_invalid", _("Unknown gift card code.")
            )
        return [cards[code] for code in dict.fromkeys(normalized)]

    @classmethod
    def plan_redemption(
        cls,
        codes,
        amount_due: Money,
        *,
        without: Collection[int],
        lock: bool = False,
    ) -> RedemptionPlan:
        """Compute how much the given cards can settle of ``amount_due``.

        Smallest balance first (drains near-empty cards), respecting
        the provider minimum-charge floor on partial coverage. The
        SAME math runs in the checkout quote and, locked, at order
        creation, which records this plan — so the order is created at
        the total the shopper was quoted.

        ``without`` are the unpaid orders the one being priced replaces:
        what they hold of a card is there to spend again. The creation
        credits it back (``credit_refund``) before it records the plan, so
        under ``lock`` their cards are locked too, with or without *codes*
        (:meth:`_lock_cards`), before any card is read.
        """
        if lock:
            cls._lock_cards(codes, without=without)
        currency = amount_due.currency
        empty = RedemptionPlan(Money(0, currency), [])
        if not codes:
            return empty
        if not cls.is_enabled():
            raise GiftCardError(
                "gift_card_invalid", _("Gift cards are not available.")
            )

        cards = cls._load_cards(codes)
        if not cards:
            return empty

        balances = {card.pk: card.balance_without(without) for card in cards}
        for card in cards:
            balance = balances[card.pk]
            if not card.redeems(balance):
                raise GiftCardError(
                    "gift_card_not_redeemable",
                    _(
                        "Gift card %(code)s is not redeemable "
                        "(inactive, expired or empty)."
                    )
                    % {"code": card.code},
                )
            # A card's balance is denominated in its OWN currency, and
            # the plan below compares raw Decimals. Without this, a $100
            # card settled a EUR 100 order one-for-one and extinguished
            # EUR 100 of liability against roughly EUR 92 of instrument.
            # There is no FX rate anywhere in this codebase to convert
            # with, and inventing 1:1 silently is the worst of the
            # options — so refuse, and say which card.
            if balance.currency != currency:
                raise GiftCardError(
                    "gift_card_currency_mismatch",
                    _(
                        "Gift card %(code)s is in %(card_currency)s and "
                        "cannot pay for a %(order_currency)s order."
                    )
                    % {
                        "code": card.code,
                        "card_currency": balance.currency,
                        "order_currency": currency,
                    },
                )

        due = Decimal(amount_due.amount)
        if due <= 0:
            return empty

        ordered = sorted(cards, key=lambda card: balances[card.pk].amount)
        per_card: list[tuple[GiftCard, Decimal]] = []
        remaining = due
        for card in ordered:
            if remaining <= 0:
                break
            take = min(Decimal(balances[card.pk].amount), remaining)
            if take <= 0:
                continue
            per_card.append((card, take))
            remaining -= take

        # Respect the provider minimum-charge floor on partial
        # coverage: trim the redemption so the provider remainder is
        # never a sub-minimum sliver (it stays on the card instead).
        # Popping a fully-trimmed card changes the remainder again, so
        # iterate; ``per_card`` is the single source of truth and the
        # planned amount is always its sum — the ledger rows written
        # by ``record_plan`` and ``order.gift_card_amount`` must agree
        # to the cent.
        while per_card:
            planned = sum(take for _, take in per_card)
            shortfall = due - planned
            if shortfall <= 0 or shortfall >= MIN_PROVIDER_CHARGE:
                break
            trim = MIN_PROVIDER_CHARGE - shortfall
            card, take = per_card[-1]
            if take - trim <= 0:
                per_card.pop()
            else:
                per_card[-1] = (card, take - trim)

        planned = sum((take for _, take in per_card), start=Decimal(0))
        return RedemptionPlan(Money(planned, currency), per_card)

    @classmethod
    def record_plan(cls, plan: RedemptionPlan, order) -> Money:
        """Write the REDEEM rows for a plan built with ``lock=True``
        inside the SAME transaction. Returns the settled total for
        ``order.gift_card_amount``."""
        for card, take in plan.per_card:
            GiftCardTransaction.objects.create(
                gift_card=card,
                kind=GiftCardTransactionKind.REDEEM,
                amount=-take,
                order=order,
                description=f"Order #{order.id}",
            )
        if plan.per_card:
            order.metadata["gift_cards"] = [
                {"code": card.code, "amount": str(take)}
                for card, take in plan.per_card
            ]
        return plan.amount

    # ── purchase flow ──────────────────────────────────────────────

    @classmethod
    def validate_purchase_amount(cls, amount: Decimal) -> None:
        minimum = Decimal(str(store_setting("GIFT_CARD_MIN_AMOUNT")))
        maximum = Decimal(str(store_setting("GIFT_CARD_MAX_AMOUNT")))
        if not (minimum <= amount <= maximum):
            raise GiftCardError(
                "gift_card_invalid_amount",
                _("Gift card amount must be between %(min)s and %(max)s EUR.")
                % {"min": minimum, "max": maximum},
            )

    @classmethod
    def complete_purchase(
        cls,
        purchase: GiftCardPurchase,
        payment_id: str = "",
        transaction_id: str = "",
    ) -> GiftCard | None:
        """Webhook-driven: mint + schedule delivery once payment lands.

        Idempotent via the status guard — webhook retries and the
        duplicate Stripe event classes both funnel through here.
        """
        if purchase.status == GiftCardPurchaseStatus.PAID:
            return purchase.gift_cards.first()

        purchase.status = GiftCardPurchaseStatus.PAID
        if payment_id:
            purchase.payment_id = payment_id
        # Stripe's payment id IS the transaction; Viva's order code is not.
        purchase.provider_transaction_id = transaction_id or payment_id
        purchase.save(
            update_fields=["status", "payment_id", "provider_transaction_id"]
        )

        card = cls.issue(
            purchase.amount,
            source=GiftCardSource.PURCHASE,
            issued_to=purchase.buyer,
            recipient_email=purchase.recipient_email,
            recipient_name=purchase.recipient_name,
            sender_name=purchase.sender_name,
            message=purchase.message,
            deliver_at=purchase.deliver_at,
            purchase=purchase,
            description=f"Purchase {purchase.uuid}",
        )

        purchase_id = purchase.pk
        dispatch_on_commit(tasks.send_gift_card_purchase_receipt, [purchase_id])
        if GiftCard.objects.due_for_delivery().filter(pk=card.pk).exists():
            dispatch_on_commit(tasks.deliver_gift_card_email, [card.id])
        return card

    @classmethod
    def _reverse_purchase(cls, purchase) -> str:
        """The provider took a purchase's payment back: refunds that reach
        the purchase amount, or a dispute lost (:meth:`lose_dispute`).

        Returns ``"processed"`` / ``"skipped"`` (the webhook's
        ``VivaWebhookEvent`` outcome vocabulary). A pending purchase is
        simply cancelled. A completed one voids what is still on every
        card it issued, whether or not the card was touched, so the money
        the provider took back can never be spent. What was already spent
        is gone for good: it is recorded on the purchase
        (``unrecovered_amount``), logged as an error and mailed to staff,
        because clawing back spent value is a human decision.
        """
        if purchase.status == GiftCardPurchaseStatus.PENDING:
            purchase.status = GiftCardPurchaseStatus.CANCELED
            purchase.save(update_fields=["status"])
            return "processed"

        if purchase.status == GiftCardPurchaseStatus.PAID:
            outcome = "processed"
            cls._void_cards(purchase)
            purchase.status = GiftCardPurchaseStatus.CANCELED
        elif purchase.status == GiftCardPurchaseStatus.CANCELED:
            # Its card was voided before; what is lost may have changed since.
            outcome = "skipped"
        else:
            return "skipped"

        before = purchase.unrecovered_amount
        purchase.unrecovered_amount = GiftCardWithdrawalService.lost(purchase)
        purchase.save(update_fields=["status", "unrecovered_amount"])
        # A withdrawal statement waiting for this money is answered by it.
        GiftCardWithdrawalService.recheck(purchase.pk)
        if purchase.unrecovered_amount > before:
            cls._alert_unrecovered(purchase)
        return outcome

    @staticmethod
    def _void_cards(purchase) -> None:
        """Empty and disable every card of *purchase*, keeping the ledger
        append-only. A standing withdrawal's entries name it: they are not
        staff's removals."""
        statement = GiftCardWithdrawalService.standing(purchase)
        for card in purchase.gift_cards.all():
            balance = Decimal(card.balance.amount)
            if balance > 0:
                GiftCardTransaction.objects.create(
                    gift_card=card,
                    kind=GiftCardTransactionKind.ADJUST,
                    amount=-balance,
                    withdrawal=statement,
                    description=(
                        f"Voided — payment reversed (purchase {purchase.uuid})"
                    ),
                )
            card.status = GiftCardStatus.DISABLED
            card.save(update_fields=["status"])
            logger.warning(
                "Gift card %s voided after payment reversal of purchase %s",
                card.code,
                purchase.uuid,
            )

    @classmethod
    def record_provider_refunds(
        cls, purchase: GiftCardPurchase, *, refunded: Decimal, since: Decimal
    ) -> str:
        """The provider's refunds of a purchase's payment now add up to
        *refunded*, of which *since* were made after its standing withdrawal
        statement was sent. The purchase row must be locked by the caller.
        Returns the webhook's outcome, as :meth:`_reverse_purchase`.

        Reaching the price reverses the purchase; less than the price leaves
        the card the value the buyer still owns, and answers a withdrawal
        statement. Fewer than recorded means a refund failed: staff are told,
        and a purchase those refunds had cancelled is paid again when the
        buyer withdrew from it, so what is owed counts once more (its card
        stays blocked). Not after a lost dispute: the buyer has the money
        from their bank."""
        previous = purchase.refunded_amount
        purchase.refunded_amount = refunded
        fields = ["refunded_amount"]
        statement = GiftCardWithdrawalService.standing(purchase)
        if statement is not None and statement.refunded_since != since:
            statement.refunded_since = since
            statement.save(update_fields=["refunded_since", "updated_at"])
        if refunded >= purchase.amount.amount:
            purchase.save(update_fields=fields)
            return cls._reverse_purchase(purchase)
        if (
            statement is not None
            and purchase.status == GiftCardPurchaseStatus.CANCELED
            and purchase.dispute_status != GiftCardDisputeStatus.LOST
        ):
            purchase.status = GiftCardPurchaseStatus.PAID
            fields.append("status")
        purchase.save(update_fields=fields)
        GiftCardWithdrawalService.recheck(purchase.pk)
        purchase.refresh_from_db(fields=["unrecovered_amount"])
        if refunded < previous:
            cls._alert_failed_refund(purchase, previous - refunded)
        return "processed"

    @classmethod
    def add_provider_refund(
        cls, purchase: GiftCardPurchase, amount: Decimal
    ) -> str:
        """:meth:`record_provider_refunds` for a provider that reports each
        refund once and lists none (Viva): *amount* more was refunded, after
        any standing statement."""
        statement = GiftCardWithdrawalService.standing(purchase)
        return cls.record_provider_refunds(
            purchase,
            refunded=purchase.refunded_amount + amount,
            since=Decimal(0)
            if statement is None
            else statement.refunded_since + amount,
        )

    @classmethod
    def _alert_failed_refund(cls, purchase, failed: Decimal) -> None:
        logger.error(
            "A refund of %s of gift card purchase %s FAILED",
            failed,
            purchase.uuid,
        )
        cls._send_reversal_alert(
            purchase, GiftCardReversalReason.REFUND_FAILED, failed
        )

    @classmethod
    def _alert_unrecovered(cls, purchase) -> None:
        logger.error(
            "Payment for gift card purchase %s was REVERSED but %s of %s was "
            "already spent or paid back — manual ops intervention required",
            purchase.uuid,
            purchase.unrecovered_amount,
            purchase.amount,
        )
        cls._send_reversal_alert(
            purchase, GiftCardReversalReason.LOST, purchase.unrecovered_amount
        )

    @staticmethod
    def _send_reversal_alert(
        purchase, reason: GiftCardReversalReason, amount: Decimal
    ) -> None:
        try:
            send.send_email(
                "ops.gift_card_reversal",
                GiftCardReversal(purchase, reason, amount),
            )
        except Exception:
            logger.exception(
                "Could not send the gift-card payment alert (%s) for %s",
                reason,
                purchase.uuid,
            )

    # ── disputes ───────────────────────────────────────────────────
    # Each is called with the purchase row locked.

    @classmethod
    def open_dispute(
        cls, purchase, dispute_id: str, *, read_now: bool = False
    ) -> bool:
        """The payment of a purchase is in dispute: record it and tell staff,
        once per dispute. Nothing is voided yet: until the dispute is lost
        the money is still the merchant's to defend.

        Returns whether staff were told: ``False`` for a dispute already
        announced or closed (a redelivered or late event). *read_now*: the
        provider was asked how the payment stands now, so a dispute it
        reports open after a win is a new round of it.
        """
        reopened = (
            read_now and purchase.dispute_status == GiftCardDisputeStatus.WON
        )
        if purchase.dispute_id == dispute_id and not reopened:
            return False
        purchase.dispute_id = dispute_id
        if purchase.dispute_status != GiftCardDisputeStatus.LOST:
            purchase.dispute_status = GiftCardDisputeStatus.OPEN
        purchase.save(update_fields=["dispute_id", "dispute_status"])

        logger.error(
            "Payment for gift card purchase %s is DISPUTED", purchase.uuid
        )
        cls._send_reversal_alert(
            purchase,
            GiftCardReversalReason.DISPUTED,
            GiftCardWithdrawalService.awaited(purchase),
        )
        return True

    @classmethod
    def lose_dispute(cls, purchase, dispute_id: str) -> str:
        """A dispute of the payment was lost, or the buyer's bank claimed it
        back: the payment is reversed for good. Returns the outcome of
        :meth:`_reverse_purchase`."""
        purchase.dispute_id = dispute_id
        purchase.dispute_status = GiftCardDisputeStatus.LOST
        purchase.save(update_fields=["dispute_id", "dispute_status"])
        return cls._reverse_purchase(purchase)

    @classmethod
    def win_dispute(cls, purchase, dispute_id: str) -> bool:
        """A dispute closed without taking the payment: what staff were told
        not to pay while it was open is asked for again. Returns whether it
        was the dispute that stood open."""
        if purchase.dispute_status == GiftCardDisputeStatus.LOST or (
            purchase.dispute_id not in {"", dispute_id}
        ):
            return False
        was_open = purchase.dispute_status == GiftCardDisputeStatus.OPEN
        purchase.dispute_id = dispute_id
        purchase.dispute_status = GiftCardDisputeStatus.WON
        purchase.save(update_fields=["dispute_id", "dispute_status"])
        if not was_open:
            return False
        awaited = GiftCardWithdrawalService.awaited(purchase)
        if awaited > 0:
            statement = GiftCardWithdrawalService.standing(purchase)
            if statement is not None:
                GiftCardWithdrawalService.ask_again(statement)
            else:
                cls._send_reversal_alert(
                    purchase, GiftCardReversalReason.DISPUTE_WON, awaited
                )
        return True

    # ── refunds ────────────────────────────────────────────────────

    @classmethod
    def credit_refund(
        cls,
        order,
        amount: Decimal | None = None,
        refund_attempt=None,
    ) -> Decimal:
        """Return gift-card value to the cards that gave it for *order*:
        *amount* of it, or everything not back yet when ``amount`` is
        ``None`` (a cancel). Returns what was credited.

        An order is refunded onto its cards in parts (``RefundService.
        refund_order`` pays the provider first, then what the order paid
        with gift cards), so a card can be credited more than once for one
        order. What a card is owed is what it gave (REDEEM) less what has
        come back (REFUND_CREDIT), and it is read UNDER THE CARD'S ROW LOCK
        (cards locked in id order, so two credits cannot deadlock): a second
        credit that raced the first finds nothing owed and credits nothing,
        so the cap at what the card gave holds without a unique constraint.
        *amount* is shared out in proportion to what each card is owed, to
        the cent, the last cent going to the card that can still take it;
        an *amount* that is everything owed returns each card its exact
        remainder. ``refund_attempt`` names the refund that made the credit.
        """

        if amount is not None and refund_attempt is None:
            # The ledger limits a credit that names no refund to one per
            # card per order (the whole redemption of a cancel); a part is
            # credited for the refund that makes it.
            raise ValueError(
                "A part of a redemption is credited for a refund attempt"
            )
        with transaction.atomic():
            gave = {
                row["gift_card_id"]: -row["total"]
                for row in GiftCardTransaction.objects.filter(
                    order=order, kind=GiftCardTransactionKind.REDEEM
                )
                .values("gift_card_id")
                .annotate(total=Sum("amount"))
            }
            if not gave:
                return Decimal(0)
            cards = {
                card.pk: card
                for card in GiftCard.objects.select_for_update()
                .filter(pk__in=gave)
                .order_by("pk")
            }
            back = {
                row["gift_card_id"]: row["total"]
                for row in GiftCardTransaction.objects.filter(
                    order=order, kind=GiftCardTransactionKind.REFUND_CREDIT
                )
                .values("gift_card_id")
                .annotate(total=Sum("amount"))
            }
            owed = {
                card_id: gave[card_id] - back.get(card_id, Decimal(0))
                for card_id in sorted(cards)
                if gave[card_id] - back.get(card_id, Decimal(0)) > 0
            }
            total_owed = sum(owed.values(), Decimal(0))
            want = total_owed if amount is None else min(amount, total_owed)
            if want <= 0:
                return Decimal(0)
            shares = cls._share_by_owed(owed, want)
            for card_id, share in shares.items():
                if share <= 0:
                    continue
                GiftCardTransaction.objects.create(
                    gift_card=cards[card_id],
                    kind=GiftCardTransactionKind.REFUND_CREDIT,
                    amount=share,
                    order=order,
                    refund_attempt=refund_attempt,
                    description=f"Refund of order #{order.id}",
                )
                cls._keep_refund_spendable(cards[card_id])
                if (purchase_id := cards[card_id].purchase_id) is not None:
                    GiftCardWithdrawalService.recheck_after_commit(purchase_id)
            return sum(shares.values(), Decimal(0))

    @staticmethod
    def _share_by_owed(
        owed: dict[int, Decimal], want: Decimal
    ) -> dict[int, Decimal]:
        """*want* split over the cards in proportion to what each is owed:
        each share rounded down to the cent, the cents left over handed
        out one by one to the cards that can still take them. Everything
        owed is each card's exact remainder."""
        total = sum(owed.values(), Decimal(0))
        if want >= total:
            return dict(owed)
        cent = Decimal("0.01")
        shares = {
            card_id: (want * due / total).quantize(cent, rounding="ROUND_DOWN")
            for card_id, due in owed.items()
        }
        left = want - sum(shares.values(), Decimal(0))
        for card_id, due in owed.items():
            if left <= 0:
                break
            give = min(left, due - shares[card_id])
            shares[card_id] += give
            left -= give
        return shares

    @classmethod
    def _keep_refund_spendable(cls, card) -> None:
        """Give a lapsed card a fresh window when money returns to it.

        A card can expire while its value is sitting on an order that is
        refunded later. The credit then landed on a card that
        `plan_redemption` refuses (`is_redeemable` is False) and that
        `expire_cards` reclaims on its next run — matching ACTIVE,
        past-`expires_at`, balance now positive. The customer's refund
        was destroyed within a day, and the only trace was
        "Expired N gift cards" while the refund task had reported
        success.

        Refunding money and then confiscating it is not a defensible
        outcome under any expiry policy, so the card gets the same
        window a newly issued one gets, counted from now.
        """
        if card.expires_at is None or card.expires_at > timezone.now():
            return
        fresh = cls.default_expiry()
        if fresh is None:
            return
        previous = card.expires_at
        card.expires_at = fresh
        card.save(update_fields=["expires_at"])
        logger.info(
            "Gift card %s had expired at %s; extended to %s so the "
            "refund credited to it stays spendable",
            card.code,
            previous,
            fresh,
        )

    # ── expiry ─────────────────────────────────────────────────────

    @classmethod
    def sync_pause(cls) -> None:
        """Bring the store's record of gift-card pauses in line with its
        switch: open a span while gift cards are off; when they are back
        on, close it and move every active card's expiry forward by it,
        so no card loses validity while it could not be spent.

        Run when the switch changes (``tenant.switches``) and by the
        daily expiry sweep, which also opens a span for a store that was
        already off before spans were recorded.
        """
        now = timezone.now()
        if not cls.is_enabled():
            GiftCardPause.open_at(now)
            return
        span = GiftCardPause.close_at(now)
        if span is None or span.ended_at is None:
            return
        # The elapsed off time as plain seconds: a timedelta reaches
        # PostgreSQL as an interval of whole days, which it adds as calendar
        # days in the session time zone (Europe/Athens), so a span across a
        # DST change would move a card by an hour more or less than the
        # time gift cards were actually off.
        off = RawSQL(
            "make_interval(secs => %s)",
            ((span.ended_at - span.started_at).total_seconds(),),
            output_field=DurationField(),
        )
        GiftCard.objects.filter(
            status=GiftCardStatus.ACTIVE,
            expires_at__gt=span.started_at,
        ).update(expires_at=F("expires_at") + off, updated_at=now)

    @classmethod
    def expire_cards(cls) -> int:
        """Write EXPIRE rows for expired cards with a positive balance.

        The negative row equals the remaining balance (never more —
        the loyalty min-clamp rule), so an expired card sums to zero.

        Nothing expires while gift cards are off, and the time they were
        off does not count (``sync_pause``).
        """
        cls.sync_pause()
        if not cls.is_enabled():
            return 0
        now = timezone.now()
        expired = GiftCard.objects.filter(
            status=GiftCardStatus.ACTIVE,
            expires_at__isnull=False,
            expires_at__lte=now,
        )
        count = 0
        for card in expired:
            balance = Decimal(card.balance.amount)
            if balance <= 0:
                continue
            GiftCardTransaction.objects.create(
                gift_card=card,
                kind=GiftCardTransactionKind.EXPIRE,
                amount=-balance,
                description="Expired",
            )
            count += 1
        if count:
            logger.info("Expired %d gift cards", count)
        return count

    # ── lookups ────────────────────────────────────────────────────

    @classmethod
    def check(cls, code: str) -> GiftCard:
        if not cls.is_enabled():
            raise GiftCardError(
                "gift_card_invalid", _("Gift cards are not available.")
            )
        try:
            return GiftCard.objects.get(code=(code or "").strip().upper())
        except GiftCard.DoesNotExist as exc:
            raise GiftCardError(
                "gift_card_invalid", _("Unknown gift card code.")
            ) from exc

    @classmethod
    def default_currency(cls) -> str:
        return settings.DEFAULT_CURRENCY
