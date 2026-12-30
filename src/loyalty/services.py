import logging
import math
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from b2b.services import B2BService
from core.store_settings import (
    DECLARED_DEFAULTS,
    store_setting,
    store_settings,
)
from loyalty import descriptions
from loyalty.enum import PriceBasis, TransactionType
from loyalty.models.pause import LoyaltyPause
from loyalty.models.tier import LoyaltyTier
from loyalty.models.transaction import PointsTransaction
from order.checkout.discounts import CENT
from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import Order
from order.payments.payment_ledger import PaymentLedger
from tenant.features import feature_on

logger = logging.getLogger(__name__)

#: ``<prefix><ISO currency>``: points per one unit of that currency.
REDEMPTION_RATIO_PREFIX = "LOYALTY_REDEMPTION_RATIO_"

#: The code of a redemption refused because its points are worth less
#: than a cent (``LoyaltyService._validate_and_price_redemption``).
REDEMPTION_TOO_SMALL = "loyalty_redemption_too_small"


_RATE_SETTINGS = (
    "LOYALTY_POINTS_FACTOR",
    "LOYALTY_PRICE_BASIS",
    "LOYALTY_TIER_MULTIPLIER_ENABLED",
)


@dataclass(frozen=True, slots=True)
class PointsRates:
    """The store's rates for earning points, read once and reused.

    A store setting costs a Redis round trip, so a caller that prices
    several products reads these once, not once per product.
    """

    factor: Decimal
    price_basis: str
    tier_multiplier_enabled: bool

    @classmethod
    def from_settings(cls, values: dict[str, Any]) -> PointsRates:
        return cls(
            factor=Decimal(str(values["LOYALTY_POINTS_FACTOR"])),
            price_basis=values["LOYALTY_PRICE_BASIS"],
            tier_multiplier_enabled=bool(
                values["LOYALTY_TIER_MULTIPLIER_ENABLED"]
            ),
        )


def reversal_due(order: Order) -> bool:
    """Whether *order* was canceled, refunded or charged back.

    Refunded means either the order status (``RETURNED`` → ``REFUNDED``
    moves only that column) or the payment status. A lost card dispute
    moves neither: only the ledger holds it, and any part of it counts, as
    a part refund does.

    Each queues ``reverse_order_points`` once all the money is back, so
    points granted after that ran would never be taken back. Read fresh, under
    the caller's user-row lock, which the reversal takes too.
    """
    return (
        Order.objects.filter(pk=order.pk)
        .filter(
            models.Q(status__in=(OrderStatus.CANCELED, OrderStatus.REFUNDED))
            | models.Q(
                payment_status__in=(
                    PaymentStatus.REFUNDED,
                    PaymentStatus.PARTIALLY_REFUNDED,
                )
            )
        )
        .exists()
        or PaymentLedger.charged_back(order) > 0
    )


def sale_undone(order: Order) -> bool:
    """Whether the whole sale of *order* is undone now: canceled, refunded in
    full, or refunds and lost disputes cover all it received. What a reversal
    needs before it takes anything. Read fresh, under the caller's lock on the
    accounts: a refund can fail after its reversal was queued, and the award
    that follows it may have run first."""
    return Order.objects.filter(pk=order.pk).filter(
        models.Q(status__in=(OrderStatus.CANCELED, OrderStatus.REFUNDED))
        | models.Q(payment_status=PaymentStatus.REFUNDED)
    ).exists() or PaymentLedger.fully_returned(order)


class LoyaltyService:
    """Core business logic for the loyalty points and ranking system.

    All methods are classmethods that read configuration from django-extra-settings
    via Setting.get(). The service operates on an append-only transaction ledger —
    a user's balance is always derived by summing their PointsTransaction records.
    """

    @classmethod
    def is_enabled(cls) -> bool:
        """Plan AND merchant toggle — both must hold.

        The loyalty endpoints are plan-gated by DRF permissions, but
        points are earned and redeemed through order signals and order
        create, which runs with no permission classes. Read from the
        feature's row (``tenant.features``), so whatever else the
        programme needs (customer accounts) is honoured here too.
        """
        return feature_on("loyalty")

    @classmethod
    def points_rates(cls) -> PointsRates:
        """The store's earning rates, in one settings read."""
        return PointsRates.from_settings(store_settings(_RATE_SETTINGS))

    @classmethod
    def active_points_rates(cls) -> PointsRates | None:
        """The rates to show a shopper, or ``None`` while loyalty is off
        (:meth:`is_enabled`, then :meth:`points_rates`)."""
        if not cls.is_enabled():
            return None
        return cls.points_rates()

    @classmethod
    def tier_multiplier(cls, user) -> Decimal:
        """What *user*'s tier multiplies points by; 1 without a tier."""
        tier = user.loyalty_tier
        return tier.points_multiplier if tier else Decimal("1.0")

    @classmethod
    def get_price_basis_amount(cls, product, basis: str) -> Decimal:
        """Return the price amount for a LOYALTY_PRICE_BASIS value.

        Supports four price basis options:
        - price_excl_vat_no_discount: product.price
        - price_excl_vat_with_discount: product.price - product.discount_value
        - price_incl_vat_no_discount: product.price plus VAT on it
        - final_price: product.final_price (price + vat - discount)
        """
        if basis == PriceBasis.PRICE_EXCL_VAT_NO_DISCOUNT:
            return Decimal(str(product.price.amount))
        elif basis == PriceBasis.PRICE_EXCL_VAT_WITH_DISCOUNT:
            return Decimal(str(product.price.amount)) - Decimal(
                str(product.discount_value.amount)
            )
        elif basis == PriceBasis.PRICE_INCL_VAT_NO_DISCOUNT:
            return (
                Decimal(str(product.price.amount))
                * (Decimal(100) + product.vat_percent)
                / Decimal(100)
            )
        else:  # FINAL_PRICE (default)
            return Decimal(str(product.final_price.amount))

    @classmethod
    def calculate_item_points(
        cls,
        product,
        quantity: int,
        rates: PointsRates,
        tier_multiplier: Decimal = Decimal("1.0"),
    ) -> int:
        """Calculate points for a single order item.

        Formula: floor(price_basis * factor * coefficient * quantity [* tier_multiplier])
                 + (product.points * quantity)

        The tier multiplier is only applied when LOYALTY_TIER_MULTIPLIER_ENABLED is true
        and the multiplier is greater than 1.0.
        """
        price_basis = cls.get_price_basis_amount(product, rates.price_basis)
        calculated = (
            price_basis
            * rates.factor
            * Decimal(str(product.points_coefficient))
            * quantity
        )

        if rates.tier_multiplier_enabled and tier_multiplier > Decimal("1.0"):
            calculated = calculated * tier_multiplier

        return math.floor(calculated) + (product.points * quantity)

    @staticmethod
    def wholesale_blocks_accrual(order) -> bool:
        """Whether the order was wholesale-priced and the merchant has
        not opted wholesale into loyalty (``B2B_LOYALTY_ENABLED``)."""
        return bool(
            (order.metadata or {}).get("b2b_pricing")
            and not B2BService.loyalty_allowed()
        )

    @classmethod
    def _item_points(cls, order) -> list[tuple]:
        """``(item, points)`` per order line, at the buyer's current tier.

        The one place an order's points are computed: ``award_order_
        points`` stores these as EARN rows and ``get_order_points``
        previews them, so the number a customer sees before the award
        is the number the award then writes.
        """
        tier_multiplier = cls.tier_multiplier(order.user)
        rates = cls.points_rates()
        return [
            (
                item,
                cls.calculate_item_points(
                    item.product, item.quantity, rates, tier_multiplier
                ),
            )
            for item in order.items.select_related("product", "product__vat")
        ]

    @classmethod
    def get_order_points(cls, order) -> int:
        """Points the order earns for its customer; 0 when it earns none.

        Once the award ran this is what was actually written (the tier
        may have moved since, so recomputing would drift), less what a
        reversal took back: a part refund or a part chargeback takes
        nothing, so the customer still has them all. Before the award, the
        projection. Zero when the program is off, the order has no
        account, it is wholesale-priced without the opt-in, or it was
        canceled, refunded or charged back before the award — the cases
        ``award_order_points`` refuses.
        """
        if not cls.is_enabled() or not order.user_id:
            return 0

        written = PointsTransaction.objects.filter(
            reference_order=order
        ).aggregate(
            earned=Sum(
                "points",
                filter=models.Q(transaction_type=TransactionType.EARN),
            ),
            taken_back=Sum(
                "points",
                filter=models.Q(
                    transaction_type=TransactionType.ADJUST, points__lt=0
                ),
                default=0,
            ),
        )
        if written["earned"] is not None:
            # The reversal takes a bonus back only after the whole earning,
            # so what goes past the earning is the bonus's.
            return max(written["earned"] + written["taken_back"], 0)
        if reversal_due(order) or cls.wholesale_blocks_accrual(order):
            return 0
        return sum(points for _item, points in cls._item_points(order))

    @classmethod
    @transaction.atomic
    def award_order_points(cls, order_id: int) -> int:
        """Award points for all items in a completed order.

        Returns total points awarded. Idempotent — checks for existing EARN
        transactions before creating new ones.
        """
        if not cls.is_enabled():
            return 0

        try:
            order = Order.objects.select_related("user").get(id=order_id)
        except Order.DoesNotExist:
            logger.error("Order %s not found for loyalty points", order_id)
            return 0

        if not order.user_id:
            return 0

        # Wholesale orders don't accrue loyalty points unless the
        # merchant opts in: the points basis below is the RETAIL product
        # price (get_price_basis_amount), so a negotiated-price order
        # would earn full retail-basis points and redeem them against
        # further orders — a retail program silently subsidizing
        # wholesale. The order-create paths stamp the marker whenever
        # group pricing applied. Redemption is gated on the same switch
        # (see ``B2BService.loyalty_allowed``) so a wholesale cart is
        # never half in the program.
        if cls.wholesale_blocks_accrual(order):
            logger.info(
                "Order %s was wholesale-priced — skipping loyalty accrual "
                "(B2B_LOYALTY_ENABLED is off)",
                order_id,
            )
            return 0

        User = get_user_model()
        # Lock the user row so concurrent award/reverse/redeem/expire for this
        # user serialize. Under task_acks_late a task can be redelivered and
        # run twice in parallel; without the lock both pass the idempotency
        # check below before either commits, double-awarding points.
        User.objects.select_for_update().get(pk=order.user_id)

        if reversal_due(order):
            logger.info(
                "Order %s was canceled or refunded — no points to award",
                order_id,
            )
            return 0

        # Idempotency check — skip if EARN transactions already exist for this order
        if PointsTransaction.objects.get_earn_transactions_for_order(
            order
        ).exists():
            logger.info(
                "Points already awarded for order %s, skipping", order_id
            )
            return 0

        user = order.user
        transactions_to_create = []
        total_points = 0
        for item, points in cls._item_points(order):
            transactions_to_create.append(
                PointsTransaction(
                    user=user,
                    points=points,
                    transaction_type=TransactionType.EARN,
                    reference_order=order,
                    description=descriptions.EARNED
                    % {"product": item.product, "quantity": item.quantity},
                )
            )
            total_points += points

        if transactions_to_create:
            PointsTransaction.objects.bulk_create(transactions_to_create)

        # Race-safe XP increment: F() expression prevents a
        # lost-update when two concurrent award calls run in parallel.
        User.objects.filter(pk=user.pk).update(
            total_xp=F("total_xp") + total_points
        )
        # Refresh so subsequent code (and the tier recalc below) sees the new
        # value on this instance.
        user.refresh_from_db(fields=["total_xp"])

        # Recalculate the tier from the just-updated XP. Done here (not in the
        # calling task) so it reads the fresh value rather than a stale user
        # instance loaded before the award.
        cls.recalculate_tier(user)

        return total_points

    @classmethod
    @transaction.atomic
    def reverse_undone_order(cls, order_id: int) -> int:
        """:meth:`reverse_order_points` for a reversal that was queued: nothing
        when the sale stands by now (:func:`sale_undone`)."""
        order = Order.objects.get(pk=order_id)
        if order.user_id:
            get_user_model().objects.select_for_update().get(pk=order.user_id)
        if not sale_undone(order):
            logger.info("Order %s stands: no points reversed", order_id)
            return 0
        return cls.reverse_order_points(order_id)

    @classmethod
    @transaction.atomic
    def reverse_order_points(cls, order_id: int) -> int:
        """Reverse all EARN and BONUS transactions for an order.

        Returns total points reversed. Creates ADJUST transactions that negate
        the original EARN amounts, then the new-customer BONUS granted for
        this order, clamping to prevent negative balance. Only the EARN
        reversal comes off XP: the bonus never added any. A referral reward
        names no order and is taken back by ``referrals.take_back``.

        Runs whether or not the programme is on: an order cancelled or
        refunded while loyalty is off must still give back what it
        redeemed and take back what it earned, or the balances are wrong
        when the store turns loyalty back on.
        """
        try:
            order = Order.objects.select_related("user").get(id=order_id)
        except Order.DoesNotExist:
            logger.error("Order %s not found for loyalty reversal", order_id)
            return 0

        if not order.user_id:
            return 0

        User = get_user_model()
        # Lock the user row so the reversal serializes against concurrent
        # award/redeem/expire (the balance math and XP update below are
        # otherwise racy read-modify-writes).
        user = User.objects.select_for_update().get(pk=order.user_id)

        earn_transactions = (
            PointsTransaction.objects.get_earn_transactions_for_order(order)
        )
        redeem_transactions = PointsTransaction.objects.filter(
            reference_order=order,
            transaction_type=TransactionType.REDEEM,
        )
        bonus_transactions = PointsTransaction.objects.filter(
            reference_order=order,
            transaction_type=TransactionType.BONUS,
        )

        if (
            not earn_transactions.exists()
            and not redeem_transactions.exists()
            and not bonus_transactions.exists()
        ):
            return 0

        # Check if already reversed — skip if ADJUST transactions exist for
        # this order. Not the rows a refund made to give back a part of the
        # spent points (``restore_spent_points``): the order is not reversed
        # until the rest is.
        existing_adjustments = PointsTransaction.objects.filter(
            reference_order=order,
            transaction_type=TransactionType.ADJUST,
            refund_attempt__isnull=True,
        )
        if existing_adjustments.exists():
            logger.info(
                "Points already reversed for order %s, skipping", order_id
            )
            return 0

        # Restore points the customer spent on this order FIRST, before the
        # earn reversal clamps against the balance. A cancellation or refund
        # means the redemption discount no longer applies, so the redeemed
        # points must be credited back — otherwise the customer permanently
        # loses them. REDEEM points are stored negative, so the restore is the
        # absolute amount. This does not touch XP (redemption never affected
        # XP). Restoring first ensures a full earn reversal is not blocked by a
        # balance the redemption temporarily lowered.
        #
        # Not for an order that was charged back: a lost card dispute is not
        # the store undoing the order but the customer taking the money back
        # through their bank, so the points they spent on it stay spent
        # (owner decision, 2026-10-17). The earned points still come off.
        redeemed_total = (
            redeem_transactions.aggregate(total=Sum("points"))["total"] or 0
        )
        # What a part-refund already gave back is not given twice.
        already_restored = (
            PointsTransaction.objects.filter(
                reference_order=order,
                transaction_type=TransactionType.ADJUST,
                points__gt=0,
            ).aggregate(total=Sum("points"))["total"]
            or 0
        )
        restored = max(-redeemed_total - already_restored, 0)
        if restored > 0 and not PaymentLedger.charged_back(order):
            PointsTransaction.objects.create(
                user=user,
                points=restored,
                transaction_type=TransactionType.ADJUST,
                reference_order=order,
                description=descriptions.SPENT_RESTORED % {"order": order.id},
            )

        total_reversed = 0
        current_balance = cls.get_user_balance(user)
        # Points the customer already spent elsewhere cannot be taken
        # back out of a balance that no longer holds them. On (the
        # default): the whole earning comes off and the balance goes
        # negative, later earnings pay it off and a negative balance
        # blocks redeeming, so earning, spending and then refunding the
        # order cannot keep the points. Off: the reversal stops at zero and
        # the spent points survive the refund.
        allow_negative = bool(
            store_setting("LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE")
        )

        for earn_tx in earn_transactions:
            reversal_amount = earn_tx.points
            # Clamp if balance would go negative
            if not allow_negative and current_balance - reversal_amount < 0:
                reversal_amount = current_balance
                logger.warning(
                    "Clamping reversal for user %s: expected %s, actual %s",
                    user.id,
                    earn_tx.points,
                    reversal_amount,
                )

            if reversal_amount > 0:
                PointsTransaction.objects.create(
                    user=user,
                    points=-reversal_amount,
                    transaction_type=TransactionType.ADJUST,
                    reference_order=order,
                    description=descriptions.EARNED_REVERSED
                    % {"order": order.id},
                )
                current_balance -= reversal_amount
                total_reversed += reversal_amount

        # Subtract XP, clamped to 0. Safe read-modify-write: the user row is
        # locked above, so this cannot race the award path's increment.
        user.total_xp = max(0, user.total_xp - total_reversed)
        user.save(update_fields=["total_xp"])

        for bonus_tx in bonus_transactions:
            total_reversed += cls.take_back_bonus(
                user,
                bonus_tx.points,
                order=order,
                description=descriptions.NEW_CUSTOMER_REVERSED
                % {"order": order.id},
            )

        # Recalculate the tier from the just-updated XP on this fresh instance.
        cls.recalculate_tier(user)

        return total_reversed

    @classmethod
    def grant_bonus(
        cls,
        user,
        points: int,
        *,
        description: str,
        order=None,
        transaction_id: UUID,
    ) -> None:
        """Give *user* a ``BONUS``: points that add no XP and do not expire."""
        PointsTransaction.objects.create(
            uuid=transaction_id,
            user=user,
            points=points,
            transaction_type=TransactionType.BONUS,
            reference_order=order,
            description=description,
        )

    @classmethod
    def take_back_bonus(
        cls, user, points: int, *, description: str, order=None
    ) -> int:
        """Take a ``BONUS`` back from *user*, whose row the caller holds
        locked: all of it, or what the balance still has when the store
        keeps refunds from taking it below zero
        (``LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE``). Returns what was
        taken. XP is not touched: a bonus never added any."""
        if not store_setting("LOYALTY_REFUND_ALLOWS_NEGATIVE_BALANCE"):
            points = min(points, cls.get_user_balance(user))
        if points <= 0:
            return 0
        PointsTransaction.objects.create(
            user=user,
            points=-points,
            transaction_type=TransactionType.ADJUST,
            reference_order=order,
            description=description,
        )
        return points

    @classmethod
    @transaction.atomic
    def restore_spent_points(
        cls, order, points: int, refund_attempt=None
    ) -> int:
        """Give back *points* of the points the customer spent on *order*
        (a refund beyond the provider's money returns the order's value in
        proportion to what each kind of payment gave): never more than is
        still spent on it. Returns what was restored.

        Read and written under the user row lock, like the reversal, so a
        cancel and a refund racing each other cannot restore the same
        points twice. XP is not touched: spending never added any.
        """
        if points <= 0 or not order.user_id:
            return 0

        user = (
            get_user_model().objects.select_for_update().get(pk=order.user_id)
        )
        rows = PointsTransaction.objects.filter(reference_order=order)
        spent = -(
            rows.filter(transaction_type=TransactionType.REDEEM).aggregate(
                total=Sum("points")
            )["total"]
            or 0
        )
        restored = (
            rows.filter(
                transaction_type=TransactionType.ADJUST, points__gt=0
            ).aggregate(total=Sum("points"))["total"]
            or 0
        )
        grant = min(points, spent - restored)
        if grant <= 0:
            return 0
        PointsTransaction.objects.create(
            user=user,
            points=grant,
            transaction_type=TransactionType.ADJUST,
            reference_order=order,
            refund_attempt=refund_attempt,
            description=descriptions.SPENT_RESTORED % {"order": order.id},
        )
        return grant

    @classmethod
    def _validate_and_price_redemption(
        cls,
        user,
        points_amount: int,
        currency: str,
        max_discount: Decimal,
        *,
        without: Collection[int],
        lock: bool,
    ) -> Decimal:
        """Shared validation + pricing for a redemption WITHOUT writing.

        Raises ValidationError on any rule violation; returns the
        discount, rounded half up to the cent — both ``redeem_points`` and the
        checkout quote go through this, so the amount the shopper is
        quoted and the amount later persisted on the order cannot drift.

        ``lock=True`` takes ``select_for_update`` on the user row: run
        inside the order-create transaction it guarantees a subsequent
        ``redeem_points`` in the SAME transaction cannot fail on
        balance (the lock is held until commit).
        """
        if not cls.is_enabled():
            raise ValidationError(_("Loyalty system is currently disabled."))

        if points_amount <= 0:
            raise ValidationError(_("Points amount must be positive."))

        # A currency is redeemable when the platform declares its ratio.
        ratio_key = f"{REDEMPTION_RATIO_PREFIX}{currency}"
        if ratio_key not in DECLARED_DEFAULTS:
            supported = sorted(
                name.removeprefix(REDEMPTION_RATIO_PREFIX)
                for name in DECLARED_DEFAULTS
                if name.startswith(REDEMPTION_RATIO_PREFIX)
            )
            raise ValidationError(
                _(
                    "Unsupported currency: %(currency)s. Supported: %(supported)s"
                )
                % {"currency": currency, "supported": ", ".join(supported)}
            )

        if lock:
            User = get_user_model()
            User.objects.select_for_update().get(pk=user.pk)

        balance = PointsTransaction.objects.get_balance(user, without=without)
        if points_amount > balance:
            raise ValidationError(
                _(
                    "Insufficient points balance. Available: %(balance)s, Requested: %(amount)s"
                )
                % {"balance": balance, "amount": points_amount}
            )

        # Money has cents: rounded here, once, so the quote, the payment
        # intent, the order's ``loyalty_discount`` and the per-line
        # snapshots the receipt reads all hold one figure. Left
        # unrounded, 103 points at 200 a euro (0.515) were 0.52 on the
        # order and 0.51 over its lines, and the order's VAT lines could
        # not be written.
        ratio = Decimal(str(store_setting(ratio_key)))
        discount = (Decimal(str(points_amount)) / ratio).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        if discount <= 0:
            # Points worth less than half a cent buy nothing: redeeming
            # them would spend the points for a discount of 0.00.
            minimum = (ratio * CENT / 2).to_integral_value(
                rounding=ROUND_CEILING
            )
            raise ValidationError(
                _(
                    "%(amount)s points are worth less than one cent. "
                    "Redeem at least %(minimum)s points."
                )
                % {"amount": points_amount, "minimum": minimum},
                code=REDEMPTION_TOO_SMALL,
            )

        if discount > max_discount:
            raise ValidationError(
                _(
                    "Loyalty discount (%(discount)s %(currency)s) exceeds the "
                    "maximum allowed amount (%(max)s %(currency)s). Points can "
                    "only be applied against the products total."
                )
                % {
                    "discount": discount,
                    "currency": currency,
                    "max": max_discount,
                }
            )

        return discount

    @classmethod
    def preview_redemption(
        cls,
        user,
        points_amount: int,
        currency: str,
        max_discount: Decimal,
        *,
        without: Collection[int],
        lock: bool = False,
    ) -> Decimal:
        """Price a redemption without redeeming.

        Used by the checkout quote, and under lock by order creation, so
        the amount due already reflects the loyalty discount (the
        redemption itself still happens at order creation). Same validations and the same exact Decimal as
        ``redeem_points``.

        ``without`` are the unpaid orders the one being priced replaces: the
        points they hold are there to spend. The creation gives them back
        (``reverse_order_points``) before it redeems.
        """
        return cls._validate_and_price_redemption(
            user,
            points_amount,
            currency,
            max_discount,
            without=without,
            lock=lock,
        )

    @classmethod
    @transaction.atomic
    def redeem_points(
        cls,
        user,
        points_amount: int,
        currency: str,
        max_discount: Decimal,
        order=None,
    ) -> Decimal:
        """Redeem points for a monetary discount.

        Returns the discount amount. Validates that the loyalty system is enabled,
        the points amount is positive, the currency is supported, the user
        has sufficient balance, and the discount does not exceed max_discount
        (the products total, excluding shipping and payment fees).

        If an order is provided, stores loyalty_points_redeemed and loyalty_discount
        in the Order's metadata JSON field and sets reference_order on the transaction.
        """
        # Lock the user row to prevent concurrent redemption requests
        # from both passing the balance check.
        discount = cls._validate_and_price_redemption(
            user, points_amount, currency, max_discount, without=(), lock=True
        )

        # Idempotency: at most one redemption per order. Enforced here under
        # the user-row lock (not only in the view) so two concurrent requests
        # for the same order serialize — the second sees the first's committed
        # REDEEM and is rejected instead of both draining the balance.
        if (
            order is not None
            and PointsTransaction.objects.filter(
                reference_order=order,
                transaction_type=TransactionType.REDEEM,
            ).exists()
        ):
            raise ValidationError(
                _("Points have already been redeemed for this order.")
            )

        PointsTransaction.objects.create(
            user=user,
            points=-points_amount,
            transaction_type=TransactionType.REDEEM,
            reference_order=order,
            description=descriptions.SPENT
            % {
                "points": points_amount,
                "discount": discount,
                "currency": currency,
            },
        )

        # Store redemption metadata in Order if provided (Requirement 4.5)
        if order is not None:
            order.store_value_in_metadata(
                {
                    "loyalty_points_redeemed": points_amount,
                    "loyalty_discount": str(discount),
                }
            )

        return discount

    @classmethod
    def get_user_balance(cls, user) -> int:
        """Get user's current points balance from the transaction ledger."""
        return PointsTransaction.objects.get_balance(user)

    @classmethod
    def get_user_level(cls, user) -> int:
        """Calculate user's level from total_xp.

        Formula: 1 + floor(total_xp / XP_PER_LEVEL)
        """
        xp_per_level = store_setting("LOYALTY_XP_PER_LEVEL")
        return 1 + (user.total_xp // xp_per_level)

    @classmethod
    def get_user_tier(cls, user) -> LoyaltyTier | None:
        """Get the highest qualifying tier for user's current level."""
        level = cls.get_user_level(user)
        return LoyaltyTier.objects.get_for_level(level)

    @classmethod
    def get_user_summary(cls, user, *, without: Collection[int]) -> dict:
        """Balance/level/tier snapshot in ``LoyaltySummarySerializer``
        shape — shared by the storefront summary endpoint and the
        agent-facing loyalty resource. The balance is the one to spend at
        a checkout that replaces the unpaid orders ``without``."""
        tier = cls.get_user_tier(user)
        next_tier = LoyaltyTier.objects.get_next_tier(tier)
        points_to_next_tier = None
        if next_tier is not None:
            xp_per_level = store_setting("LOYALTY_XP_PER_LEVEL")
            xp_needed_for_next_tier = (
                next_tier.required_level - 1
            ) * xp_per_level
            points_to_next_tier = max(
                0, xp_needed_for_next_tier - user.total_xp
            )
        return {
            "points_balance": PointsTransaction.objects.get_balance(
                user, without=without
            ),
            "total_xp": user.total_xp,
            "level": cls.get_user_level(user),
            "tier": tier,
            "points_to_next_tier": points_to_next_tier,
        }

    @classmethod
    def recalculate_tier(cls, user) -> None:
        """Recalculate and update user's tier based on current XP."""
        new_tier = cls.get_user_tier(user)
        new_tier_id = new_tier.id if new_tier else None
        if user.loyalty_tier_id != new_tier_id:
            user.loyalty_tier = new_tier
            user.save(update_fields=["loyalty_tier"])

    @classmethod
    def sync_pause(cls) -> None:
        """Bring the store's record of loyalty pauses in line with its
        switch: a span stays open while the programme is off and closes
        when it is back on. Run when the switch changes
        (``tenant.switches``) and by the daily expiry sweep.
        """
        now = timezone.now()
        if cls.is_enabled():
            LoyaltyPause.close_at(now)
        else:
            LoyaltyPause.open_at(now)

    @classmethod
    def process_expiration(cls) -> int:
        """Process all expired points.

        Returns count of EXPIRE transactions created. When
        LOYALTY_POINTS_EXPIRATION_DAYS is 0, no expiration occurs. None
        occurs while the programme is off either, and a point's age
        counts only the time the programme was on (``LoyaltyPause``):
        shoppers cannot spend points while it is off, so that time must
        not eat into them.
        """
        cls.sync_pause()
        if not cls.is_enabled():
            return 0
        expiration_days = store_setting("LOYALTY_POINTS_EXPIRATION_DAYS")
        if expiration_days <= 0:
            return 0

        cutoff_date = LoyaltyPause.active_cutoff(
            timezone.now(), timedelta(days=expiration_days)
        )
        expirable = list(
            PointsTransaction.objects.get_expirable_transactions(cutoff_date)
        )

        # Group by user so each user's running balance is tracked (and its row
        # locked) while its expirations are written.
        User = get_user_model()
        by_user: dict[int, list] = defaultdict(list)
        for earn_tx in expirable:
            by_user[earn_tx.user_id].append(earn_tx)

        count = 0
        for user_id, earns in by_user.items():
            with transaction.atomic():
                user = User.objects.select_for_update().get(pk=user_id)
                balance = cls.get_user_balance(user)
                for earn_tx in earns:
                    # Never expire more than the user currently holds. Points
                    # already spent (redeemed) must not drive the balance
                    # negative — expiring the full original EARN amount when it
                    # was partially spent is the bug. Still record a (possibly
                    # zero) EXPIRE marker so the earn is not reconsidered next
                    # run.
                    expire_amount = min(earn_tx.points, max(0, balance))
                    PointsTransaction.objects.create(
                        user=user,
                        points=-expire_amount,
                        transaction_type=TransactionType.EXPIRE,
                        description=descriptions.EXPIRED
                        % {"transaction": earn_tx.id},
                    )
                    balance -= expire_amount
                    count += 1

        return count

    @classmethod
    @transaction.atomic
    def check_new_customer_bonus(cls, user, order) -> int:
        """Award new customer bonus if applicable.

        Returns bonus points awarded, or 0 if not applicable. The bonus is
        awarded only on the user's first order (no prior EARN transactions
        excluding the current order).
        """
        if not store_setting("LOYALTY_NEW_CUSTOMER_BONUS_ENABLED"):
            return 0

        User = get_user_model()
        # Lock the user row so two concurrent first orders can't both pass the
        # "no prior EARN" check and each award the bonus.
        User.objects.select_for_update().get(pk=user.pk)

        if reversal_due(order):
            return 0

        # Check if user has any prior EARN transactions (excluding current order)
        if (
            PointsTransaction.objects.filter(
                user=user,
                transaction_type=TransactionType.EARN,
            )
            .exclude(reference_order=order)
            .exists()
        ):
            return 0

        bonus_points = store_setting("LOYALTY_NEW_CUSTOMER_BONUS_POINTS")
        cls.grant_bonus(
            user,
            bonus_points,
            description=descriptions.NEW_CUSTOMER,
            transaction_id=uuid4(),
            order=order,
        )

        return bonus_points
