"""Attach and detach a cart's coupon code."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction

from b2b.services import B2BPricingService
from cart.models import Cart
from promotion.engine.eligibility import dead_window_reason
from promotion.engine.evaluation import PromotionEngine
from promotion.engine.results import CartDiscountResult
from promotion.enum import CouponRejectionReason, PromotionTrigger
from promotion.models import CartPromotionCode, PromotionCode


class CouponError(ValidationError):
    """A coupon code was refused; ``reason`` is machine-readable."""

    def __init__(self, reason: str):
        self.reason = str(reason)
        label = dict(CouponRejectionReason.choices).get(
            reason, CouponRejectionReason.INVALID.label
        )
        super().__init__(str(label))


class CouponService:
    """Attach/detach coupon codes on a cart."""

    @classmethod
    def apply(cls, cart, raw_code: str, *, user=None) -> CartDiscountResult:
        if not PromotionEngine.is_enabled():
            raise CouponError(CouponRejectionReason.INVALID)

        normalized = (raw_code or "").strip().upper()
        try:
            code = PromotionCode.objects.select_related("promotion").get(
                code=normalized,
                is_active=True,
                promotion__trigger=PromotionTrigger.CODE,
            )
        except PromotionCode.DoesNotExist as exc:
            raise CouponError(CouponRejectionReason.INVALID) from exc

        if not code.promotion.is_live:
            raise CouponError(dead_window_reason(code.promotion))

        with transaction.atomic():
            # Lock the cart row before touching CartPromotionCode so applying
            # a coupon takes locks in the same Cart -> CartPromotionCode order
            # as checkout and payment settlement's cart cleanup (#839).
            if (
                Cart.objects.select_for_update().filter(pk=cart.pk).first()
                is None
            ):
                raise CouponError(CouponRejectionReason.INVALID)
            # v1 policy: one coupon per cart — applying a new code
            # replaces the previous one (schema supports several).
            CartPromotionCode.objects.filter(cart=cart).delete()
            CartPromotionCode.objects.create(cart=cart, code=code)

        result = PromotionEngine.evaluate(cart, user=user)
        rejected = {c: r for c, r in result.rejected}
        if normalized in rejected:
            # The code exists but this cart/customer cannot use it —
            # detach it again and surface the precise reason.
            CartPromotionCode.objects.filter(cart=cart).delete()
            raise CouponError(rejected[normalized])
        return result

    @classmethod
    def merge(cls, source: Cart, target: Cart) -> None:
        """Settle which code *target* carries once the lines of *source* have
        moved to it, before *source* is deleted with the code it holds.

        The target keeps its own code unless an order would be refused for
        it (``CartDiscountResult.blocking_rejections``, judged for the
        target's owner on the merged lines). Then, or when it has none, the
        source's code comes along, only if an order would not be refused for
        that one. With neither usable the target stays as it was, its own
        code included: the cart says what is wrong with it.

        A code that cannot be judged (promotions are off, no line is left)
        is not brought along. The caller holds the row lock of both carts.
        """
        offered = CartPromotionCode.objects.filter(cart=source)
        if (
            not PromotionEngine.is_enabled()
            or not offered.exists()
            or not target.items.exists()
        ):
            return
        own = CartPromotionCode.objects.filter(cart=target)
        # The prices its owner pays, as every other reader of the cart.
        B2BPricingService.bind_cart(target, target.user)
        if own.exists() and not cls._refuses_order(target):
            return
        with transaction.atomic():
            own.delete()
            offered.update(cart=target)
            if cls._refuses_order(target):
                transaction.set_rollback(True)

    @staticmethod
    def _refuses_order(cart: Cart) -> bool:
        """Whether an order of *cart* would be refused for its code."""
        result = PromotionEngine.evaluate(cart, user=cart.user)
        return bool(result.blocking_rejections)

    @classmethod
    def remove(cls, cart) -> None:
        CartPromotionCode.objects.filter(cart=cart).delete()

    @classmethod
    def clear_used(cls, cart, order) -> None:
        """Detach the codes *order* used from the *cart* it left standing:
        their redemption rows are the durable record.

        Called once the order's lines leave the cart. Until then an unpaid
        order's codes stay on it, for the checkout that replaces the order.
        """
        CartPromotionCode.objects.filter(
            cart=cart, code__redemptions__order=order
        ).delete()
