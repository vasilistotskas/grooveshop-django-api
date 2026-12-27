"""``PromotionEngine``: the entry point every surface evaluates a cart
with, and the classification the coupon picker shares."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal

from django.conf import settings
from djmoney.money import Money

from b2b.services import B2BPricingService, B2BService
from core.store_settings import store_setting
from promotion.engine.benefits import claim_for, gift_entitlement
from promotion.engine.eligibility import (
    automatic_candidates,
    basket_refusal,
    check_eligibility,
    collect_candidates,
)
from promotion.engine.results import (
    NEW_LINE_PK,
    AppliedPromotion,
    CartDiscountResult,
    EarnedPromotion,
    NearMissEntry,
    SimulatedLine,
)
from promotion.engine.stacking import settle, settle_codes
from promotion.engine.teasers import (
    bxgy_shortfall,
    items_after_teaser,
    minimum_near_miss,
    worthless_code_reason,
)
from promotion.enum import BenefitType, CouponRejectionReason
from promotion.models import Promotion, PromotionCode
from tenant.membership import tenant_plan_allows
lazy from cart.models import Cart, CartItem
lazy from order.payments.unpaid_orders import ReplaceableOrders


class PromotionEngine:
    """Stateless evaluation of promotions against a cart."""

    @classmethod
    def is_enabled(cls) -> bool:
        """Plan AND merchant toggle — both must hold.

        The coupon endpoints are plan-gated by DRF permissions, but
        AUTOMATIC promotions never touch them: they are collected
        during order create, which runs with no permission classes.
        See tenant.membership.tenant_plan_allows.
        """

        if not tenant_plan_allows("promotions_enabled"):
            return False
        return bool(store_setting("PROMOTIONS_ENABLED"))

    @classmethod
    def evaluate(
        cls,
        cart,
        *,
        user=None,
        email: str = "",
        lock: bool = False,
        items: Sequence[CartItem | SimulatedLine] | None = None,
        replaceable: ReplaceableOrders | None = None,
    ) -> CartDiscountResult:
        """Compute the discount the cart is entitled to right now.

        ``lock=True`` takes ``select_for_update`` on the candidate
        Promotion rows — use it ONLY inside the order-create
        transaction so usage-limit enforcement is race-free. The
        preview surfaces (cart read, the checkout quote) evaluate
        without locks; order creation recomputes with the lock held
        and is the source of truth.

        ``items`` are the cart's lines as the caller already read them:
        the checkout quote prices the lines it evaluated, from one read.
        They may hold a line the cart does not have yet
        (``SimulatedLine``), to learn what it would get with it. Without
        them the engine reads the lines itself.

        ``replaceable`` are the cart's unpaid orders a checkout of it would
        replace, evaluated as if they did not exist; the quote passes the
        ones it prices everything else by. Without them the engine reads
        the cart's itself.
        """
        if replaceable is None:
            replaceable = ReplaceableOrders(cart)
        result = CartDiscountResult()
        if not cls.is_enabled():
            return result

        # Wholesale carts don't stack retail promotions unless the
        # merchant explicitly opts in (B2B_ALLOW_PROMOTIONS) — a
        # negotiated B2B price plus a retail promo double-discounts
        # silently. One gate here covers every caller (cart preview,
        # quote, order create), because pricing always binds
        # before evaluation on those paths. Attached codes surface as
        # COMBINATION_DISALLOWED (non-blocking, ACP vocabulary): a new
        # apply_coupon gets a clear refusal instead of silently
        # attaching a dead code, while order create proceeds without a
        # discount — exactly what the preview showed.
        if (
            B2BPricingService.cart_pricing_active(cart)
            and not B2BService.promotions_allowed()
        ):
            result.codes = list(
                cart.applied_codes.values_list("code__code", flat=True)
            )
            result.rejected.extend(
                (code, str(CouponRejectionReason.COMBINATION_DISALLOWED))
                for code in result.codes
            )
            return result

        cart_items = (
            list(items)
            if items is not None
            else list(cart.items.select_related("product"))
        )
        if not cart_items:
            return result

        currency = settings.DEFAULT_CURRENCY
        items_total = sum(
            (item.total_price.amount for item in cart_items), Decimal(0)
        )

        candidates, rejected, result.codes = collect_candidates(cart, lock=lock)
        result.rejected.extend(rejected)

        earned, applicable_free_shipping = cls.classify(
            candidates,
            cart_items=cart_items,
            items_total=items_total,
            currency=currency,
            user=user,
            email=email,
            replaceable=replaceable,
            result=result,
        )

        result.applied = settle(earned, cart_items, currency, result)
        result.free_shipping = applicable_free_shipping
        result.near_miss = [
            entry
            for entry in result.near_miss
            if cls._teaser_holds(
                entry,
                candidates,
                cart=cart,
                cart_items=cart_items,
                currency=currency,
                user=user,
                email=email,
                replaceable=replaceable,
            )
        ]
        return result

    @classmethod
    def single_unit_promotions(
        cls,
        promotions: list[Promotion],
        product,
        unit_price: Money,
    ) -> list[AppliedPromotion]:
        """Which of ``promotions`` lower one unit of ``product`` bought
        alone, and by how much.

        Runs the rules a cart is charged with (``settle``) over a one-line
        cart, so a listing price and the cart cannot disagree.
        The caller passes only promotions that need nothing from the
        basket (``promotion.offers.price_reducing_promotions``).
        """
        items = [SimulatedLine(NEW_LINE_PK, product, 1, unit_price)]
        result = CartDiscountResult()
        result.applied = settle(
            [
                EarnedPromotion(promotion, None, claim_for(promotion, items))
                for promotion in promotions
            ],
            items,
            settings.DEFAULT_CURRENCY,
            result,
        )
        return result.applied

    @classmethod
    def single_unit_discount(
        cls,
        promotions: list[Promotion],
        product,
        unit_price: Money,
    ) -> Decimal:
        """What :meth:`single_unit_promotions` take off together."""
        return sum(
            (
                entry.amount.amount
                for entry in cls.single_unit_promotions(
                    promotions, product, unit_price
                )
            ),
            Decimal(0),
        )

    @classmethod
    def lowest_single_unit_discount(
        cls,
        automatic: list[Promotion],
        codes: list[Promotion],
        product,
        unit_price: Money,
    ) -> Decimal:
        """The most a cart of one ``product`` can take off it: what the
        *automatic* promotions do, alone or beside the code of one of
        *codes*, since a cart holds one code (``CouponService.apply``).

        The caller passes only promotions that ask nothing of the shopper
        (``promotion.offers.load_price_promotions``). What one asks of the
        basket is judged here, on that cart: a minimum the piece meets by
        itself is no condition.
        """
        given = cls.earned_by_one(automatic, product, unit_price)
        return max(
            cls.single_unit_discount([*given, *code], product, unit_price)
            for code in (
                [],
                *(
                    [code]
                    for code in cls.earned_by_one(codes, product, unit_price)
                ),
            )
        )

    @classmethod
    def single_unit_carts(
        cls,
        offers: Sequence[tuple[Promotion, PromotionCode | None]],
        *,
        automatic: Sequence[Promotion],
        product,
        unit_price: Money,
    ) -> dict[int, Decimal]:
        """By promotion, for those of *offers* that a cart of one ``product``
        gets: what that cart takes off the piece in all.

        The cart is the checkout's: the *automatic* promotions that are live,
        and the offer's code applied to them, for a shopper nobody knows yet.
        A code the cart is no cheaper with is refused there, and is left out
        here.
        """
        line = [SimulatedLine(NEW_LINE_PK, product, 1, unit_price)]
        currency = settings.DEFAULT_CURRENCY
        replaceable = ReplaceableOrders(None)

        def earned(
            candidates: list[tuple[Promotion, PromotionCode | None]],
        ) -> list[EarnedPromotion]:
            return cls.classify(
                candidates,
                cart_items=line,
                items_total=unit_price.amount,
                currency=currency,
                user=None,
                email="",
                replaceable=replaceable,
                result=CartDiscountResult(),
            )[0]

        given = earned(
            [
                (promotion, None)
                for promotion in automatic
                # They take nothing off a line.
                if promotion.benefit_type
                not in (BenefitType.FREE_SHIPPING, BenefitType.FREE_GIFT)
            ]
        )
        without = settle(given, line, currency, CartDiscountResult())
        taken_off: dict[int, Decimal] = {}
        for promotion, code in offers:
            applied = (
                without
                if code is None
                else settle_codes(
                    [*given, *earned([(promotion, code)])],
                    without,
                    line,
                    currency,
                    CartDiscountResult(),
                )
            )
            if any(entry.promotion.pk == promotion.pk for entry in applied):
                taken_off[promotion.pk] = sum(
                    (entry.amount.amount for entry in applied), Decimal(0)
                )
        return taken_off

    @staticmethod
    def earned_by_one(
        promotions: Iterable[Promotion], product, unit_price: Money
    ) -> list[Promotion]:
        """Those of *promotions* a cart of one ``product`` meets the terms
        of."""
        line = [SimulatedLine(NEW_LINE_PK, product, 1, unit_price)]
        return [
            promotion
            for promotion in promotions
            if basket_refusal(promotion, line, unit_price.amount) is None
        ]

    @classmethod
    def evaluate_single_unit(
        cls,
        product,
        unit_price: Money,
        *,
        user,
        email: str,
        replaceable: ReplaceableOrders,
    ) -> CartDiscountResult:
        """What a cart holding one ``product`` and nothing else gets.

        No code is applied: the automatic promotions only, through the
        classification and split over lines :meth:`evaluate` charges a cart
        with, over one line at ``unit_price`` (``Cart.unit_price_of``, or
        ``product.final_price`` where there is no cart). The discount, the
        free shipping and the gifts it grants are the ones checkout would
        grant that cart. For a shopper not known yet (no ``user``, no
        ``email``) ``first_order_only`` promotions are left out, as for any
        anonymous cart (``check_eligibility``).
        """
        result = CartDiscountResult()
        if not cls.is_enabled():
            return result
        line = SimulatedLine(NEW_LINE_PK, product, 1, unit_price)
        items = [line]
        currency = settings.DEFAULT_CURRENCY
        earned, free_shipping = cls.classify(
            automatic_candidates(),
            cart_items=items,
            items_total=line.total_price.amount,
            currency=currency,
            user=user,
            email=email,
            replaceable=replaceable,
            result=result,
        )
        result.applied = settle(earned, items, currency, result)
        result.free_shipping = free_shipping
        return result

    @classmethod
    def _teaser_holds(
        cls,
        entry: NearMissEntry,
        candidates: list[tuple[Promotion, PromotionCode | None]],
        *,
        cart: Cart,
        cart_items,
        currency: str,
        user,
        email: str,
        replaceable: ReplaceableOrders,
    ) -> bool:
        """Would doing what the teaser says get its promotion granted?

        A teaser is a promise, so it is checked against the engine
        itself: the cart is rebuilt as it would be once the shopper adds
        what the teaser asks for, and the full classification and split
        over its lines run over it. Only a teaser whose promotion then
        holds a line is shown. That rules out every way the promise could
        break — a promotion a better one beats on every line it covers
        (demo store, 2026-10-10: "-5% from 3 items" teased on two cables,
        where the third cable unlocks a "2+1" worth more), a free gift that
        is out of stock.
        """
        future_items = items_after_teaser(entry, cart_items, cart=cart)
        if future_items is None:
            return False
        future_total = sum(
            (item.total_price.amount for item in future_items), Decimal(0)
        )
        scratch = CartDiscountResult()
        earned, _free_shipping = cls.classify(
            candidates,
            cart_items=future_items,
            items_total=future_total,
            currency=currency,
            user=user,
            email=email,
            replaceable=replaceable,
            result=scratch,
        )
        chosen = settle(earned, future_items, currency, scratch)
        granted = {entry.promotion.pk for entry in chosen}
        granted |= {promotion.pk for promotion, _code in scratch.non_monetary}
        return entry.promotion.pk in granted

    @classmethod
    def classify(
        cls,
        candidates: list[tuple[Promotion, PromotionCode | None]],
        *,
        cart_items,
        items_total: Decimal,
        currency: str,
        user,
        email: str,
        replaceable: ReplaceableOrders,
        result: CartDiscountResult,
    ) -> tuple[list[EarnedPromotion], bool]:
        """Eligibility, then benefit amount, for a candidate set.

        Fills ``result`` with the rejections, near-miss teasers, gift
        entitlements and non-monetary redemption rows it discovers, and
        returns the PRE-STACKING monetary entries plus whether shipping
        is waived. Split out of ``evaluate`` because the checkout coupon
        picker (``CouponPickerService.available``) has to run exactly this
        classification over a different candidate set — an unattached
        coupon each time — and a second copy of the rules would drift
        from the one the cart is actually charged with.
        """
        earned: list[EarnedPromotion] = []
        eligible: list[tuple[Promotion, PromotionCode | None]] = []
        for promotion, code in candidates:
            reason = check_eligibility(
                promotion,
                code,
                cart_items=cart_items,
                items_total=items_total,
                currency=currency,
                user=user,
                email=email,
                replaceable=replaceable,
            )
            if reason is not None:
                if code is not None:
                    result.rejected.append((code.code, str(reason)))
                elif reason == str(CouponRejectionReason.MINIMUM_NOT_MET):
                    entry = minimum_near_miss(
                        promotion, cart_items, items_total
                    )
                    if entry is not None:
                        result.near_miss.append(entry)
                continue
            eligible.append((promotion, code))

        free_shipping: list[tuple[Promotion, PromotionCode | None]] = []
        for promotion, code in eligible:
            if promotion.benefit_type == BenefitType.FREE_SHIPPING:
                # Free shipping has no amount to conflict over — it
                # always combines (``stackable`` is ignored, see the
                # model help_text). Settled after the loop, once it is
                # known whether an automatic promotion already waives it.
                free_shipping.append((promotion, code))
                continue
            if promotion.benefit_type == BenefitType.FREE_GIFT:
                entitlement = gift_entitlement(
                    promotion, replaceable=replaceable
                )
                if entitlement is not None:
                    result.gift_items.append(entitlement)
                    result.non_monetary.append((promotion, code))
                elif code is not None:
                    # No gift it could hand over, so applying the code
                    # would change nothing.
                    result.rejected.append(
                        (
                            code.code,
                            str(CouponRejectionReason.GIFT_UNAVAILABLE),
                        )
                    )
                continue
            claim = claim_for(promotion, cart_items)
            if claim.worth <= 0:
                # Worth nothing on this cart yet. An automatic buy-X-
                # get-Y short of its first group becomes an "add N more"
                # teaser; a code is refused, never accepted for nothing.
                shortfall = (
                    bxgy_shortfall(promotion, cart_items)
                    if promotion.benefit_type == BenefitType.BXGY
                    else None
                )
                if code is None:
                    if shortfall is not None:
                        result.near_miss.append(shortfall)
                    continue
                result.rejected.append(
                    (code.code, worthless_code_reason(shortfall))
                )
                continue
            earned.append(EarnedPromotion(promotion, code, claim))

        # A free-shipping code on a cart an automatic promotion already
        # ships free would change nothing, so it is refused like a
        # stacking loser rather than "applied" with no effect.
        waived = any(code is None for _promotion, code in free_shipping)
        for promotion, code in free_shipping:
            if code is not None and waived:
                result.rejected.append(
                    (
                        code.code,
                        str(CouponRejectionReason.COMBINATION_DISALLOWED),
                    )
                )
                continue
            result.non_monetary.append((promotion, code))
        applicable_free_shipping = bool(free_shipping)

        return earned, applicable_free_shipping
