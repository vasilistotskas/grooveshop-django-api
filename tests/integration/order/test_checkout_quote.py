"""``POST /cart/quote`` and the total an order is created at (#635).

The quote is ``OrderQuoteService.quote``, the function order creation
runs under its locks. These tests pin the wire: a row that depends on a
choice the request did not make is null, and every refusal has a code.
``test_free_threshold_basis.py`` pins that the quote and order creation
agree on the amount.
"""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from djmoney.money import Money
from measurement.measures import Weight
from rest_framework.test import APIClient

from cart.factories import CartItemFactory
from cart.models import Cart, CartItem
from country.factories import CountryFactory
from order.checkout.quote import OrderQuoteService
from order.checkout.quote_types import ExpectedTotal, ShippingChoice
from order.checkout.service import CheckoutService
from order.checkout.shipping_quote import ShippingQuote
from order.exceptions import (
    OrderTotalChangedError,
    PickupPointUnfitError,
)
from order.models.order import Order
from order.serializers.quote import CheckoutQuoteSerializer
from pay_way.factories import PayWayFactory
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories import PromotionCodeFactory, PromotionFactory
from promotion.models import CartPromotionCode, PromotionRedemption
from shipping.exceptions import ShippingParcelTooLargeError
from shipping.interfaces import get_provider
from shipping_acs import config as acs_config
from shipping_acs.exceptions import AcsAPIError
from tests.utils.checkout import (
    UNQUOTED,
    priced,
)
from tests.utils.checkout_quote import (
    FEE,
    PRICE,
    QUOTE_PATH,
    SHIPPING,
    THRESHOLD,
    TOTAL,
    _address,
    _checkout,
    _choices,
    _money,
    _post_order,
    _post_quote,
    _product,
    _quote,
    _store_settings,
)
from tests.utils.legal import checkout_acceptance
from tests.utils.shipping import enable_rate

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("checkout_legal_documents"),
]


@pytest.fixture(autouse=True)
def _features_on():
    with _store_settings():
        yield


class TestPartialQuote:
    """A row is priced once its choice is made, and null until then."""

    def test_nothing_chosen(self, documented):
        checkout = _checkout()

        response = _post_quote(checkout)

        assert response.status_code == 200, response.content
        documented(response, QUOTE_PATH, "post")
        quote = response.json()
        assert _money(quote["itemsSubtotal"]) == PRICE
        assert _money(quote["discountTotal"]) == 0
        assert _money(quote["freeThresholdValue"]) == PRICE
        assert _money(quote["loyaltyDiscount"]) == 0
        assert quote["appliedPromotions"] == []
        assert quote["appliedCoupons"] == []
        assert quote["blockingCoupon"] is None
        assert quote["currency"] == "EUR"
        [line] = quote["lines"]
        assert line["productId"] == checkout.product.id
        assert _money(line["totalPrice"]) == PRICE
        for row in (
            "shipping",
            "paymentMethodFee",
            "giftCardAmount",
            "grandTotal",
            "amountDue",
            "expectedTotal",
            "shippingOptions",
        ):
            assert quote[row] is None, row
        # Pay ways need no delivery to be priced: the fee is judged on
        # the products alone.
        offered = {row["id"]: row for row in quote["payWays"]}
        assert _money(offered[checkout.pay_way.id]["fee"]) == FEE
        assert offered[checkout.pay_way.id]["waived"] is False

    def test_a_country_lists_the_deliveries_at_their_price(self):
        checkout = _checkout()

        quote = _quote(checkout, country_id=checkout.country.alpha_2)

        assert quote["shipping"] is None
        assert quote["amountDue"] is None
        [option] = quote["shippingOptions"]
        assert option["kind"] == "home_delivery"
        assert _money(option["price"]) == SHIPPING
        assert option["waivedBy"] is None
        assert option["exceedsMaxWeight"] is False
        assert option["compartmentSize"] is None

    def test_a_delivery_without_a_pay_way(self):
        checkout = _checkout()

        quote = _quote(
            checkout,
            shipping_kind="home_delivery",
            country_id=checkout.country.alpha_2,
        )

        assert _money(quote["shipping"]["price"]) == SHIPPING
        assert quote["paymentMethodFee"] is None
        assert quote["grandTotal"] is None
        assert quote["amountDue"] is None
        assert quote["expectedTotal"] is None

    def test_a_pay_way_without_a_delivery(self):
        checkout = _checkout()

        quote = _quote(checkout, pay_way_id=checkout.pay_way.id)

        assert _money(quote["paymentMethodFee"]["amount"]) == FEE
        assert quote["shipping"] is None
        assert quote["amountDue"] is None

    def test_both_chosen_is_a_total(self, documented):
        checkout = _checkout()

        response = _post_quote(checkout, **_choices(checkout))

        assert response.status_code == 200, response.content
        documented(response, QUOTE_PATH, "post")
        quote = response.json()
        assert _money(quote["grandTotal"]) == TOTAL
        assert _money(quote["giftCardAmount"]) == 0
        assert _money(quote["amountDue"]) == TOTAL
        assert quote["expectedTotal"] == {"amount": 2500, "currency": "EUR"}


class TestQuoteRows:
    def test_a_threshold_waives_the_delivery_and_the_fee(self):
        checkout = _checkout(Decimal("60.00"))

        quote = _quote(checkout, **_choices(checkout))

        assert quote["shipping"] == {"price": 0, "waivedBy": "threshold"}
        assert quote["paymentMethodFee"] == {"amount": 0, "waived": True}
        assert _money(quote["amountDue"]) == Decimal("60.00")
        [option] = quote["shippingOptions"]
        assert option["waivedBy"] == "threshold"
        offered = {row["id"]: row for row in quote["payWays"]}
        assert offered[checkout.pay_way.id]["waived"] is True
        assert _money(offered[checkout.pay_way.id]["fee"]) == 0

    def test_a_promotion_waives_every_delivery(self):
        checkout = _checkout()
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FREE_SHIPPING,
        )

        quote = _quote(checkout, **_choices(checkout))

        assert quote["shipping"] == {"price": 0, "waivedBy": "promotion"}
        assert [row["waivedBy"] for row in quote["shippingOptions"]] == [
            "promotion"
        ]
        assert _money(quote["amountDue"]) == PRICE + FEE

    def test_a_discount_is_itemised(self):
        checkout = _checkout()
        promotion = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal("5.00"),
        )

        quote = _quote(checkout, **_choices(checkout))

        assert _money(quote["discountTotal"]) == Decimal("5.00")
        [applied] = quote["appliedPromotions"]
        assert applied["promotionId"] == promotion.id
        assert applied["code"] is None
        assert _money(applied["amount"]) == Decimal("5.00")
        assert _money(quote["amountDue"]) == TOTAL - Decimal("5.00")

    def test_a_coupon_order_creation_refuses_is_reported(self):
        """Order creation refuses this cart (``invalid_coupon``); the
        quote says so instead of failing, and prices without the code."""
        checkout = _checkout()
        promotion = PromotionFactory(usage_limit_total=1)
        code = PromotionCodeFactory(promotion=promotion)
        PromotionRedemption.objects.create(
            promotion=promotion, code=code, amount=Money(Decimal(5), "EUR")
        )
        CartPromotionCode.objects.create(cart=checkout.cart, code=code)

        quote = _quote(checkout, **_choices(checkout))

        assert quote["blockingCoupon"]["code"] == code.code
        assert "usage_limit" in quote["blockingCoupon"]["reason"]
        assert _money(quote["discountTotal"]) == 0
        assert _money(quote["amountDue"]) == TOTAL


class TestQuoteLines:
    """The quote names the lines it priced: the ones its subtotal, its
    parcel and its digest were computed from (agent-gateway #205)."""

    def _two_lines_and_a_discount(self):
        checkout = _checkout()
        second = _product(Decimal("7.50"))
        CartItemFactory(cart=checkout.cart, product=second, quantity=2)
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal("5.00"),
        )
        return checkout

    def test_each_line_at_the_price_it_was_quoted(self, documented):
        checkout = self._two_lines_and_a_discount()

        response = _post_quote(checkout, **_choices(checkout))

        assert response.status_code == 200, response.content
        documented(response, QUOTE_PATH, "post")
        quote = response.json()
        lines = {line["id"]: line for line in quote["lines"]}
        items = list(checkout.cart.items.all())
        assert set(lines) == {item.id for item in items}
        for item in items:
            line = lines[item.id]
            assert line["productId"] == item.product_id
            assert line["productName"] == item.product.safe_translation_getter(
                "name", any_language=True
            )
            assert line["quantity"] == item.quantity
            assert _money(line["unitPrice"]) == item.final_price.amount
            assert _money(line["totalPrice"]) == item.total_price.amount
        assert sum(_money(line["totalPrice"]) for line in lines.values()) == (
            _money(quote["itemsSubtotal"])
        )
        assert (
            sum(_money(line["promotionDiscount"]) for line in lines.values())
            == _money(quote["discountTotal"])
            == Decimal("5.00")
        )

    def test_the_digest_covers_exactly_these_lines(self):
        checkout = self._two_lines_and_a_discount()
        shipping = ShippingChoice.of(_choices(checkout))

        quote = OrderQuoteService.quote(
            checkout.cart, user=checkout.user, shipping=shipping
        )

        rendered = CheckoutQuoteSerializer(quote).data["lines"]
        assert [
            (line["id"], line["product_id"], line["quantity"])
            for line in rendered
        ] == [
            (line.item_id, line.product.pk, line.quantity)
            for line in quote.lines
        ]
        assert quote.cart_digest == OrderQuoteService.cart_digest(
            quote.lines,
            quote.promotion,
            shipping=shipping,
            weight_grams=quote.weight_grams,
        )

    def test_the_promotions_are_evaluated_over_the_lines_it_prices(self):
        """One read of the cart's lines: a cart write cannot land between
        the promotions' read and the priced lines'."""
        checkout = self._two_lines_and_a_discount()

        with CaptureQueriesContext(connection) as queries:
            quote = OrderQuoteService.quote(
                checkout.cart,
                user=checkout.user,
                shipping=ShippingChoice.of(_choices(checkout)),
            )

        line_reads = [
            query["sql"]
            for query in queries.captured_queries
            if f'FROM "{CartItem._meta.db_table}"' in query["sql"]
        ]
        assert len(line_reads) == 1, line_reads
        assert quote.promotion.line_discounts.keys() <= {
            line.item_id for line in quote.lines
        }
        assert (
            sum(line.promotion_discount for line in quote.lines)
            == quote.discount_total.amount
        )

    def test_the_verdicts_are_on_the_codes_the_promotions_judged(self):
        """A coupon swapped after the promotions were evaluated is not
        reported with the discount of the one they judged."""
        checkout = _checkout()
        judged = PromotionCodeFactory(
            promotion=PromotionFactory(
                trigger=PromotionTrigger.CODE,
                benefit_type=BenefitType.FIXED_AMOUNT,
                benefit_value=Decimal("5.00"),
            )
        )
        swapped_in = PromotionCodeFactory(
            promotion=PromotionFactory(
                trigger=PromotionTrigger.CODE,
                benefit_type=BenefitType.FREE_SHIPPING,
            )
        )
        CartPromotionCode.objects.create(cart=checkout.cart, code=judged)
        evaluate = PromotionEngine.evaluate

        def evaluate_then_swap(*args, **kwargs):
            result = evaluate(*args, **kwargs)
            CartPromotionCode.objects.filter(cart=checkout.cart).update(
                code=swapped_in
            )
            return result

        with patch.object(
            PromotionEngine, "evaluate", side_effect=evaluate_then_swap
        ):
            quote = OrderQuoteService.quote(checkout.cart, user=checkout.user)

        [verdict] = quote.coupons
        assert verdict.code == judged.code
        assert verdict.amount == quote.discount_total.amount == Decimal("5.00")

    def test_a_changed_line_changes_the_lines_and_the_digest_together(self):
        checkout = _checkout()
        before = _quote(checkout, **_choices(checkout))

        checkout.cart.items.update(quantity=2)
        after = _quote(checkout, **_choices(checkout))

        assert [line["quantity"] for line in before["lines"]] == [1]
        assert [line["quantity"] for line in after["lines"]] == [2]
        assert before["cartDigest"] != after["cartDigest"]

    def test_each_attached_code_with_what_it_does(self):
        checkout = _checkout()
        free_shipping = PromotionCodeFactory(
            promotion=PromotionFactory(
                trigger=PromotionTrigger.CODE,
                benefit_type=BenefitType.FREE_SHIPPING,
            )
        )
        exhausted = PromotionFactory(usage_limit_total=1)
        refused = PromotionCodeFactory(promotion=exhausted)
        PromotionRedemption.objects.create(
            promotion=exhausted, code=refused, amount=Money(Decimal(5), "EUR")
        )
        for code in (free_shipping, refused):
            CartPromotionCode.objects.create(cart=checkout.cart, code=code)

        quote = _quote(checkout, **_choices(checkout))

        coupons = {entry["code"]: entry for entry in quote["appliedCoupons"]}
        assert coupons[free_shipping.code] == {
            "code": free_shipping.code,
            "amount": 0,
            "freeShipping": True,
            "gift": False,
            "rejection": None,
        }
        assert coupons[refused.code]["rejection"] == (
            "discount_code_usage_limit_reached"
        )
        assert quote["blockingCoupon"]["code"] == refused.code


class TestQuoteRefusals:
    def test_no_cart_is_404_and_creates_none(self):
        checkout = _checkout(user=False)
        carts = Cart.objects.count()

        response = APIClient().post(
            reverse("cart-quote"),
            {},
            format="json",
            HTTP_X_CART_ID=str(uuid4()),
        )

        assert response.status_code == 404
        assert response.json()["code"] == "cart_not_found"
        assert Cart.objects.count() == carts
        assert checkout.cart.items.exists()

    def test_an_account_cart_is_not_reached_by_its_id(self):
        """An anonymous caller naming a signed-in shopper's cart gets 404,
        never that cart and never another one."""
        checkout = _checkout()
        carts = Cart.objects.count()

        response = _post_quote(checkout, client=APIClient())

        assert response.status_code == 404
        assert response.json()["code"] == "cart_not_found"
        assert Cart.objects.count() == carts

    def test_an_empty_cart(self):
        checkout = _checkout()
        checkout.cart.items.all().delete()

        response = _post_quote(checkout)

        assert response.status_code == 400
        assert response.json()["code"] == "cart_empty"

    def test_a_delivery_the_store_does_not_offer(self, documented):
        """A delivery that cannot be priced has its own code, so a client
        drops the selection instead of matching translated text."""
        checkout = _checkout()
        elsewhere = CountryFactory()

        response = _post_quote(
            checkout,
            **{**_choices(checkout), "country_id": elsewhere.alpha_2},
        )

        assert response.status_code == 400
        documented(response, QUOTE_PATH, "post")
        body = response.json()
        assert body["code"] == body["reason"] == "shipping_unavailable"
        assert body["detail"]
        assert "fieldErrors" not in body

    def test_a_cart_too_heavy_for_the_delivery(self):
        checkout = _checkout()
        enable_rate(checkout.country, price=SHIPPING, max_weight_grams=1)
        checkout.product.weight = Weight(kg=2)
        checkout.product.save()

        response = _post_quote(checkout, **_choices(checkout))

        assert response.status_code == 400
        assert response.json()["code"] == "shipping_weight_exceeded"

    def test_a_cart_too_large_for_the_delivery(self):
        checkout = _checkout()

        with patch.object(
            get_provider("flat_rate"),
            "assert_parcel_fits",
            side_effect=ShippingParcelTooLargeError(detail="too big"),
        ):
            response = _post_quote(checkout, **_choices(checkout))

        assert response.status_code == 400
        body = response.json()
        assert body["code"] == body["reason"] == "shipping_parcel_too_large"
        # The carrier's own wording stays in the log.
        assert "too big" not in body["detail"]

    def test_a_locker_without_the_carts_size_is_named(self):

        checkout = _checkout()

        with patch.object(
            ShippingQuote,
            "_assert_pickup_point_fits",
            side_effect=PickupPointUnfitError(
                "boxnow_locker_id",
                "Choose another one.",
                "pickup_point_too_small",
            ),
        ):
            response = _post_quote(checkout, **_choices(checkout))

        assert response.status_code == 400
        body = response.json()
        assert body["code"] == body["reason"] == "pickup_point_too_small"

    def test_order_creation_keeps_its_own_answer(self):
        """Only the quote names the refusal: order creation answers
        ``invalid_order_data`` with the field, as before."""
        checkout = _checkout()
        elsewhere = CountryFactory()

        response = _post_order(
            checkout,
            country_id=elsewhere.alpha_2,
            expected_total=UNQUOTED,
        )

        assert response.status_code == 400
        body = response.json()
        assert body["code"] == "invalid_order_data"
        assert body["fieldErrors"]["shippingProviderCode"]
        assert not Order.objects.exists()

    def test_a_pay_way_that_is_switched_off(self):
        checkout = _checkout()
        checkout.pay_way.active = False
        checkout.pay_way.save(update_fields=["active"])

        response = _post_quote(checkout, **_choices(checkout))

        assert response.status_code == 400
        assert response.json()["code"] == "pay_way_unavailable"

    def test_a_pay_way_is_accepted_exactly_when_it_is_listed(self):
        """The selection and ``payWays`` go through one rule
        (``PayWayQuote.offered_pay_ways``): a home delivery that
        names no carrier is judged by every carrier that could take it,
        and a provider the store holds no credentials for is not offered.
        Before, the selection applied neither, so the quote priced pay
        ways its own list left out."""
        checkout = _checkout()
        pay_ways = [
            checkout.pay_way,
            PayWayFactory.create_carrier_terminal_payment(),
            # No credentials in this store: not offered.
            PayWayFactory.create_online_payment(provider_code="stripe"),
            PayWayFactory.create_offline_payment(),
        ]
        listed = {
            row["id"]
            for row in _quote(checkout, **_choices(checkout))["payWays"]
        }

        accepted = {
            pay_way.id
            for pay_way in pay_ways
            if _post_quote(
                checkout, **{**_choices(checkout), "pay_way_id": pay_way.id}
            ).status_code
            == 200
        }

        assert accepted == listed & {pay_way.id for pay_way in pay_ways}
        assert checkout.pay_way.id in accepted
        assert pay_ways[2].id not in accepted

    def test_a_pay_way_that_does_not_exist(self):
        checkout = _checkout()

        response = _post_quote(
            checkout, **{**_choices(checkout), "pay_way_id": 999_999}
        )

        assert response.status_code == 404
        assert response.json()["code"] == "pay_way_not_found"

    def test_points_without_a_signed_in_customer(self):
        checkout = _checkout(user=False)

        response = _post_quote(
            checkout, **_choices(checkout), loyalty_points_to_redeem=100
        )

        assert response.status_code == 400
        assert response.json()["code"] == "loyalty_requires_authentication"

    def test_a_gift_card_that_cannot_be_used(self):
        checkout = _checkout()

        response = _post_quote(
            checkout, **_choices(checkout), gift_card_codes=["GC-NOPE-NOPE"]
        )

        assert response.status_code == 400
        assert response.json()["code"].startswith("gift_card")

    def test_a_pickup_point_needs_its_carrier(self):
        checkout = _checkout()

        response = _post_quote(
            checkout, **{**_choices(checkout), "shipping_kind": "pickup_point"}
        )

        assert response.status_code == 400
        assert response.json()["code"] == "shipping_provider_required"


@contextmanager
def _acs_prices_live(answer):
    """ACS as a live-priced home-delivery carrier whose
    ``ACS_Price_Calculation`` gives ``answer`` (or raises it). Yields the
    savepoint depth of every call: 0 extra means no transaction of the
    code under test was open, so no row lock was held.

    The client double answers pricing only, so an order placed here does
    not go on to mint its voucher: these tests are about the price, and a
    voucher minted through the double would be one ACS never issued."""
    depths: list[int] = []
    outside = len(connection.savepoint_ids)

    def price_calculation(_payload):
        depths.append(len(connection.savepoint_ids) - outside)
        if isinstance(answer, Exception):
            raise answer
        return answer

    with (
        _store_settings(ACS_DYNAMIC_PRICING_ENABLED=True),
        patch.object(acs_config, "is_configured", return_value=True),
        patch.object(acs_config, "station_origin", return_value="ΑΚ"),
        patch("shipping_acs.client.AcsClient") as client,
        patch(
            "shipping.services.ShippingService.dispatch_create_shipment_task"
        ),
    ):
        client.return_value.price_calculation.side_effect = price_calculation
        cache.clear()
        yield depths


class TestLivePrice:
    """ACS prices live, over HTTP. The answer is cached per country,
    region and weight bracket (``shipping_acs.live_quote._fetch_live_quote``)."""

    LIVE = {"Total_Ammount": 5.21}

    def _checkout(self):
        checkout = _checkout()
        enable_rate(
            checkout.country,
            provider_code="acs",
            price=SHIPPING,
            free_shipping_threshold=THRESHOLD,
        )
        return checkout

    def _creation(self, checkout) -> dict:
        return {
            "legal_acceptance": checkout_acceptance(),
            "cart": checkout.cart,
            "shipping_address": {
                **_address(checkout),
                "shipping_provider_code": "acs",
            },
            "pay_way": checkout.pay_way,
            "user": checkout.user,
        }

    def _order(self, checkout, **guards):
        """Create the order at ``guards`` (``expected_total`` and
        ``expected_cart_digest``), or else at its quote's."""
        creation = priced(**{**self._creation(checkout), **guards})
        return CheckoutService.create_order_from_cart(**creation)

    def _shown(self, checkout) -> dict:
        """What the buyer was shown: the quote's total and cart."""
        shown = priced(**self._creation(checkout))
        return {
            "expected_total": shown["expected_total"],
            "expected_cart_digest": shown["expected_cart_digest"],
        }

    def test_a_polled_quote_asks_the_carrier_once(self):
        checkout = self._checkout()
        acs = {**_choices(checkout), "shipping_provider_code": "acs"}

        with _acs_prices_live(self.LIVE) as calls:
            first = _quote(checkout, **acs)
            second = _quote(checkout, **acs)

        assert _money(first["shipping"]["price"]) == Decimal("5.21")
        assert second["shipping"] == first["shipping"]
        assert second["expectedTotal"] == first["expectedTotal"]
        assert len(calls) == 1

    def test_order_creation_asks_the_carrier_before_its_locks(self):
        """A carrier call can take seconds. Order creation makes it with
        nothing locked, and prices from the cache once it holds the cart,
        the promotions, the customer and the gift cards."""
        checkout = self._checkout()
        with _acs_prices_live(self.LIVE):
            shown = self._shown(checkout)

        # A fresh cache: the price the order is created at is asked for
        # by order creation itself.
        with _acs_prices_live(self.LIVE) as calls:
            order = self._order(checkout, **shown)

        assert order.shipping_price.amount == Decimal("5.21")
        assert calls == [0]

    def test_a_price_not_resolved_for_this_parcel_refuses_the_order(self):
        """The locked half finds no price for what it weighs (the cart
        changed after the price was resolved, or the entry expired). It
        does not ask the carrier: the creation rolls back, the cart is
        priced again with nothing locked, and the order is refused as a
        changed total with that quote."""
        checkout = self._checkout()
        # The buyer was shown the live price; its cache entry is gone by
        # the time the order is placed (``_acs_prices_live`` clears it).
        with _acs_prices_live(self.LIVE):
            shown = self._shown(checkout)

        with (
            _acs_prices_live(self.LIVE) as calls,
            patch.object(OrderQuoteService, "resolve_live_shipping"),
            pytest.raises(OrderTotalChangedError) as refused,
        ):
            self._order(checkout, **shown)

        assert refused.value.quote.charges().shipping.price.amount == Decimal(
            "5.21"
        )
        assert calls == [0]
        assert not Order.objects.exists()
        checkout.product.refresh_from_db()
        assert checkout.product.stock == 10

        with _acs_prices_live(self.LIVE) as calls:
            order = self._order(
                checkout,
                expected_total=refused.value.quote.expected_total,
                expected_cart_digest=refused.value.quote.cart_digest,
            )

        assert order.shipping_price.amount == Decimal("5.21")
        assert calls == [0]

    def test_a_carrier_that_gave_no_price_is_remembered(self):
        """ACS down: the stored rate is charged, as before. The failure is
        remembered for a minute, so the locked half knows the answer was
        "no live price" and neither it nor the next quote asks again."""
        checkout = self._checkout()
        acs = {**_choices(checkout), "shipping_provider_code": "acs"}
        down = AcsAPIError(alias="ACS_Price_Calculation", error_message="x")

        with _acs_prices_live(down) as calls:
            quote = _quote(checkout, **acs)
            order = self._order(
                checkout,
                expected_total=ExpectedTotal(**quote["expectedTotal"]),
                expected_cart_digest=quote["cartDigest"],
            )

        assert _money(quote["shipping"]["price"]) == SHIPPING
        assert order.shipping_price.amount == SHIPPING
        assert calls == [0]
