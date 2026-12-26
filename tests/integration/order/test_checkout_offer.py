"""``checkoutOffer`` on ``POST /cart/quote``: the product the checkout
offers to add, and the price adding it really costs (storefront#677)."""

from __future__ import annotations

import random
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from measurement.measures import Weight

from b2b.factories import BusinessProfileFactory, CustomerGroupFactory
from cart.models import Cart, CartItem
from giftcard.factories import GiftCardFactory
from order.checkout.offer import MAX_OFFERS_PRICED, CheckoutOfferService
from order.checkout.quote import OrderQuoteService
from order.checkout.shipping_quote import ShippingQuote
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PickupPointUnfitError
from order.factories import OrderFactory
from order.models.stock_reservation import StockReservation
from product.factories import ProductCategoryFactory
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories import PromotionCodeFactory, PromotionFactory
from promotion.models import (
    CartPromotionCode,
    Promotion,
    PromotionCode,
    PromotionRedemption,
)
from shipping.exceptions import ShippingParcelTooLargeError
from shipping.interfaces import get_provider
from tests.utils.checkout_quote import (
    FEE,
    QUOTE_PATH,
    SHIPPING,
    _checkout,
    _choices,
    _money,
    _post_order,
    _post_quote,
    _product,
    _quote,
    _store_settings,
)
from tests.utils.shipping import enable_rate
from vat.factories import VatFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("checkout_legal_documents"),
]

REWARD_PRICE = Decimal("10.00")
EMAIL = "eleni@example.com"


@pytest.fixture(autouse=True)
def _offer_on():
    with _store_settings(CHECKOUT_OFFER_ENABLED=True):
        yield


def _promotion(bought, *rewards, **kwargs):
    """ "Buy one of ``bought``, get one of ``rewards`` at -50%"."""
    promotion = PromotionFactory(
        **{
            "trigger": PromotionTrigger.AUTOMATIC,
            "benefit_type": BenefitType.BXGY,
            "buy_quantity": 1,
            "get_quantity": 1,
            "get_discount_percent": Decimal(50),
            "target_scope": TargetScope.PRODUCTS,
            **kwargs,
        }
    )
    promotion.products.set([bought])
    promotion.get_products.set(rewards)
    return promotion


def _offered(*, user=True, reward_price=REWARD_PRICE, **promotion):
    """A 20.00 product in the cart, and a 10.00 one at -50% because of it."""
    checkout = _checkout(user=user)
    reward = _product(reward_price)
    return SimpleNamespace(
        checkout=checkout,
        reward=reward,
        promotion=_promotion(checkout.product, reward, **promotion),
    )


def _paid_order(email):
    """An order that counts for a limit: the factory's random status can
    be one that was canceled unpaid."""
    return OrderFactory(
        email=email,
        user=None,
        status=OrderStatus.COMPLETED,
        payment_status=PaymentStatus.COMPLETED,
    )


def _prices(offer: dict | None):
    if offer is None:
        return None
    return _money(offer["price"]), _money(offer["offerPrice"])


def _offer(checkout, **body) -> dict | None:
    return _quote(checkout, **body)["checkoutOffer"]


def _products_total(quote: dict) -> Decimal:
    return _money(quote["itemsSubtotal"]) - _money(quote["discountTotal"])


def _add(checkout, product):
    return checkout.client.post(
        reverse("cart-item-list"),
        {"product": product.pk, "quantity": 1},
        format="json",
        HTTP_X_CART_ID=str(checkout.cart.uuid),
    )


def _assert_charged_as_shown(checkout, reward, expected, **body):
    """The offer reads ``expected`` (today, with the offer), and the quote
    after pressing the button rises by exactly the second."""
    before = _quote(checkout, **body)
    assert _prices(before["checkoutOffer"]) == tuple(map(Decimal, expected))
    assert _add(checkout, reward).status_code == 201
    after = _quote(checkout, **body)
    assert _products_total(after) - _products_total(before) == Decimal(
        expected[1]
    )
    assert after["checkoutOffer"] is None
    return before, after


class TestWhetherAStoreShowsOne:
    def test_the_offer_as_a_client_reads_it(self, documented):
        shop = _offered()

        response = _post_quote(shop.checkout)

        assert response.status_code == 200, response.content
        documented(response, QUOTE_PATH, "post")
        offer = response.json()["checkoutOffer"]
        assert _prices(offer) == (Decimal("10.00"), Decimal("5.00"))
        assert offer["pricePerUnit"] is None
        assert response.json()["lines"][0]["pricePerUnit"] is None
        assert offer["promotionId"] == shop.promotion.pk
        assert offer["name"] == shop.promotion.name
        assert offer["product"] == {
            "id": shop.reward.pk,
            "name": shop.reward.name,
            "slug": shop.reward.slug,
            "mainImagePath": shop.reward.main_image_path,
        }

    def test_off_unless_the_store_turns_it_on(self, settings):
        shop = _offered()
        [declared] = [
            row
            for row in settings.EXTRA_SETTINGS_DEFAULTS
            if row["name"] == "CHECKOUT_OFFER_ENABLED"
        ]
        assert declared["value"] is False

        with _store_settings(CHECKOUT_OFFER_ENABLED=False):
            assert _offer(shop.checkout) is None

    def test_none_with_promotions_off(self):
        shop = _offered()

        with _store_settings(
            CHECKOUT_OFFER_ENABLED=True, PROMOTIONS_ENABLED=False
        ):
            assert _offer(shop.checkout) is None

    def test_none_without_a_promotion(self):
        assert _offer(_checkout()) is None

    def test_an_offer_not_taken_is_in_no_order(self):
        """The order is placed at the quote's total, without the product."""
        shop = _offered()
        quote = _quote(shop.checkout, **_choices(shop.checkout))
        assert quote["checkoutOffer"] is not None
        assert _money(quote["amountDue"]) == Decimal("20.00") + SHIPPING + FEE

        response = _post_order(shop.checkout)

        assert response.status_code == 201, response.content
        assert [line["product"]["id"] for line in response.json()["items"]] == [
            shop.checkout.product.pk
        ]


class TestWhatMayBeOffered:
    def test_two_products_to_choose_from_stay_on_the_cart_page(self):
        checkout = _checkout()
        _promotion(checkout.product, _product(), _product())

        assert _offer(checkout) is None

    def test_the_one_left_when_the_other_sold_out(self):
        checkout = _checkout()
        gone, left = _product(REWARD_PRICE), _product(REWARD_PRICE)
        gone.stock = 0
        gone.save()
        _promotion(checkout.product, gone, left)

        assert _offer(checkout)["product"]["id"] == left.pk

    @pytest.mark.parametrize(
        "promotion",
        [
            pytest.param({"buy_quantity": 2}, id="one-more-of-the-bought"),
            pytest.param(
                {
                    "benefit_type": BenefitType.PERCENTAGE,
                    "benefit_value": Decimal(10),
                    "min_subtotal": Money(30, "EUR"),
                },
                id="an-amount-short",
            ),
            pytest.param(
                {
                    "benefit_type": BenefitType.FREE_SHIPPING,
                    "min_subtotal": Money(30, "EUR"),
                },
                id="free-shipping",
            ),
            pytest.param(
                {
                    "benefit_type": BenefitType.FREE_GIFT,
                    "min_subtotal": Money(30, "EUR"),
                },
                id="a-gift",
            ),
        ],
    )
    def test_a_promotion_with_no_single_product_to_add(self, promotion):
        assert _offer(_offered(**promotion).checkout) is None

    def test_more_of_the_same_product_is_not_offered(self):
        checkout = _checkout()
        _promotion(checkout.product, buy_quantity=2)

        assert _offer(checkout) is None

    def test_an_offer_behind_a_coupon_is_not_told(self):
        shop = _offered(trigger=PromotionTrigger.CODE)
        PromotionCodeFactory(promotion=shop.promotion)

        assert _offer(shop.checkout) is None

    def test_one_of_several_by_priority_then_age(self):
        shop = _offered(priority=5)
        checkout = shop.checkout
        second, first = _product(REWARD_PRICE), _product(REWARD_PRICE)
        _promotion(checkout.product, second, priority=5)
        assert _offer(checkout)["product"]["id"] == shop.reward.pk

        _promotion(checkout.product, first, priority=1)
        assert _offer(checkout)["product"]["id"] == first.pk

    def test_the_next_one_when_the_first_cannot_be_had(self):
        shop = _offered(priority=1)
        other = _product(REWARD_PRICE)
        _promotion(shop.checkout.product, other, priority=2)
        _held_by_another_checkout(shop.reward, shop.reward.stock)

        assert _offer(shop.checkout)["product"]["id"] == other.pk


class TestWhoSeesIt:
    def test_a_guest(self):
        shop = _offered(user=False)

        assert _prices(_offer(shop.checkout)) == (10, 5)

    def test_first_order_only(self):
        shop = _offered(user=False, first_order_only=True)
        _paid_order("known@example.com")

        assert _offer(shop.checkout) is None
        assert _offer(shop.checkout, email="known@example.com") is None
        assert _prices(_offer(shop.checkout, email=EMAIL)) == (10, 5)

    def test_once_per_customer(self):
        """Without an email the limit cannot be judged, so nothing is
        promised that the email would take back."""
        shop = _offered(user=False, usage_limit_per_customer=1)
        PromotionRedemption.objects.create(
            promotion=shop.promotion,
            order=_paid_order("used@example.com"),
            email="used@example.com",
            amount=Money(5, "EUR"),
        )

        assert _offer(shop.checkout) is None
        assert _offer(shop.checkout, email="used@example.com") is None
        assert _prices(_offer(shop.checkout, email=EMAIL)) == (10, 5)

    def test_a_signed_in_customer_within_the_limit(self):
        shop = _offered(usage_limit_per_customer=1)

        assert _prices(_offer(shop.checkout)) == (10, 5)


class TestWholesale:
    @pytest.fixture
    def wholesale(self):
        """The buyer of an offered cart pays 20% less than the shelf."""
        shop = _offered()
        BusinessProfileFactory(
            approved=True,
            user=shop.checkout.user,
            customer_group=CustomerGroupFactory(discount_percent=Decimal(20)),
        )
        return shop

    def test_none_while_promotions_do_not_stack_on_wholesale(self, wholesale):
        with (
            patch("b2b.services.feature_on", return_value=True),
            _store_settings(CHECKOUT_OFFER_ENABLED=True),
        ):
            assert _offer(wholesale.checkout) is None

    def test_unit_prices_follow_the_group_and_the_offer(self, wholesale):
        for product in (wholesale.checkout.product, wholesale.reward):
            product.net_quantity = Decimal(500)
            product.net_quantity_unit = "g"
            product.save()
        with (
            patch("b2b.services.feature_on", return_value=True),
            _store_settings(
                CHECKOUT_OFFER_ENABLED=True, B2B_ALLOW_PROMOTIONS=True
            ),
        ):
            quote = _quote(wholesale.checkout)

        [line] = quote["lines"]
        pack = {"per": "kg", "unit": "g", "quantity": 500}
        assert line["unitPrice"] == 16
        assert line["pricePerUnit"] == {
            **pack,
            "amount": 32,
            "priorAmount": None,
        }
        offer = quote["checkoutOffer"]
        assert _prices(offer) == (8, 4)
        assert offer["pricePerUnit"] == {**pack, "amount": 8, "priorAmount": 16}

    def test_both_prices_are_the_groups(self, wholesale):
        with (
            patch("b2b.services.feature_on", return_value=True),
            _store_settings(
                CHECKOUT_OFFER_ENABLED=True, B2B_ALLOW_PROMOTIONS=True
            ),
        ):
            _assert_charged_as_shown(
                wholesale.checkout, wholesale.reward, ("8.00", "4.00")
            )


class TestWhenItGoes:
    def test_pressed_twice(self):
        """The second press adds a unit as any add does; the offer pays
        for one."""
        shop = _offered()
        before = _quote(shop.checkout)

        assert _add(shop.checkout, shop.reward).status_code == 201
        assert _add(shop.checkout, shop.reward).status_code == 201

        after = _quote(shop.checkout)
        assert after["checkoutOffer"] is None
        assert _products_total(after) - _products_total(before) == 15

    def test_the_bought_product_left_the_cart(self):
        shop = _offered()
        assert _offer(shop.checkout) is not None
        shop.checkout.cart.items.update(product=_product())

        assert _offer(shop.checkout) is None

    def test_the_promotion_ended(self):
        shop = _offered()
        shop.promotion.ends_at = timezone.now() - timedelta(minutes=1)
        shop.promotion.save()

        assert _offer(shop.checkout) is None

    def test_the_promotion_is_used_up(self):
        shop = _offered(usage_limit_total=1)
        PromotionRedemption.objects.create(
            promotion=shop.promotion,
            order=_paid_order("other@example.com"),
            email="other@example.com",
            amount=Money(5, "EUR"),
        )

        assert _offer(shop.checkout) is None


class TestThePriceShownIsThePriceCharged:
    def test_half_price(self):
        shop = _offered()

        _assert_charged_as_shown(shop.checkout, shop.reward, ("10.00", "5.00"))

    def test_free(self):
        shop = _offered(get_discount_percent=Decimal(100))

        _assert_charged_as_shown(shop.checkout, shop.reward, ("10.00", "0.00"))

    def test_with_a_discount_that_combines(self):
        """10% off the order too: 30.00 less 3.00 and 5.00, where the cart
        alone was 18.00."""
        shop = _offered(stackable=True)
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.PERCENTAGE,
            benefit_value=Decimal(10),
            target_scope=TargetScope.ORDER,
            min_subtotal=Money(15, "EUR"),
            stackable=True,
        )

        _assert_charged_as_shown(shop.checkout, shop.reward, ("10.00", "4.00"))

    def test_beside_a_discount_that_does_not_combine_with_it(self):
        """4.00 off the bought product stays: the two are on different
        products, so the shopper pays 5.00 more."""
        shop = _offered(stackable=False)
        other = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(4),
            target_scope=TargetScope.PRODUCTS,
            min_subtotal=Money(15, "EUR"),
            stackable=False,
        )
        other.products.set([shop.checkout.product])

        _assert_charged_as_shown(shop.checkout, shop.reward, ("10.00", "5.00"))

    def test_with_equal_prices_the_tie_breaks_as_it_will_when_charged(self):
        """The bought and the added product both cost 10.00 and three
        promotions combine, so which of the two each one lands on decides
        the total: the added line is the newest row."""
        checkout = _checkout(Decimal("10.00"))
        reward = _product(REWARD_PRICE)
        pair = _promotion(checkout.product, stackable=True)
        pair.products.add(reward)
        off = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(8),
            target_scope=TargetScope.PRODUCTS,
            stackable=True,
        )
        off.products.set([checkout.product])
        _promotion(checkout.product, reward, stackable=True)

        _assert_charged_as_shown(checkout, reward, ("10.00", "3.00"))

    def test_not_offered_when_adding_it_makes_the_products_cheaper(self):
        """Adding it also reaches 15.00 off from 30.00: no price of the
        product says that."""
        shop = _offered(stackable=True)
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(15),
            target_scope=TargetScope.ORDER,
            min_subtotal=Money(30, "EUR"),
            stackable=True,
        )

        assert _offer(shop.checkout) is None

    def test_a_markdown_is_already_in_todays_price(self):
        shop = _offered()
        shop.reward.discount_percent = Decimal(20)
        shop.reward.save()

        _assert_charged_as_shown(shop.checkout, shop.reward, ("8.00", "4.00"))

    def test_an_offer_for_everybody_is_already_in_todays_price(self):
        """20% off the product's category lowers what it sells at alone, so
        10.00 would be a price nobody pays today."""
        shop = _offered(stackable=True)
        category = ProductCategoryFactory()
        shop.reward.category = category
        shop.reward.save()
        everybody = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.PERCENTAGE,
            benefit_value=Decimal(20),
            target_scope=TargetScope.CATEGORIES,
            stackable=True,
        )
        everybody.categories.set([category])

        _assert_charged_as_shown(shop.checkout, shop.reward, ("8.00", "3.00"))

    def test_an_order_wide_offer_for_everybody_is_in_todays_price(self):
        """10% off every order: alone in a cart the product costs 9.00."""
        shop = _offered(stackable=True)
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.PERCENTAGE,
            benefit_value=Decimal(10),
            target_scope=TargetScope.ORDER,
            stackable=True,
        )

        _assert_charged_as_shown(shop.checkout, shop.reward, ("9.00", "4.00"))

    def test_not_offered_when_it_is_no_cheaper_than_today(self):
        """The product is 5.00 less by itself: the offer takes that place
        and gives as much."""
        checkout, reward = _checkout(), _product(REWARD_PRICE)
        other = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(5),
            target_scope=TargetScope.PRODUCTS,
            stackable=False,
            # Of two worth the same, the lower priority number is granted.
            priority=1,
        )
        other.products.set([reward])
        promotion = _promotion(checkout.product, reward, stackable=False)
        # The cart page still names it: the promotion would be granted.
        cart = checkout.client.get(reverse("cart-detail")).json()
        assert [miss["promotionId"] for miss in cart["promotionNearMiss"]] == [
            promotion.pk
        ]

        assert _offer(checkout) is None

    def test_vat_is_in_both_prices_and_follows_the_added_product(self):
        shop = _offered()
        shop.reward.vat = VatFactory(value=24)
        shop.reward.save()

        _assert_charged_as_shown(shop.checkout, shop.reward, ("12.40", "6.20"))

        cart = shop.checkout.client.get(reverse("cart-detail")).json()
        # 24% inside 6.20; the 20.00 product carries none.
        assert _money(cart["totalVatValue"]) == Decimal("1.20")

    def test_delivery_is_the_next_quotes(self):
        """The added product reaches the free delivery's 50.00: the price
        of the offer says nothing of it, the next quote does."""
        shop = _offered(reward_price=Decimal("70.00"))

        before, after = _assert_charged_as_shown(
            shop.checkout,
            shop.reward,
            ("70.00", "35.00"),
            **_choices(shop.checkout),
        )

        assert _money(before["shipping"]["price"]) == SHIPPING
        assert _money(after["shipping"]["price"]) == 0

    def test_points_and_gift_cards_do_not_move_it(self):
        shop = _offered()
        card = GiftCardFactory(initial_value=Money(8, "EUR"))

        quote = _quote(
            shop.checkout,
            **_choices(shop.checkout),
            gift_card_codes=[card.code],
        )

        assert _money(quote["giftCardAmount"]) == 8
        assert _prices(quote["checkoutOffer"]) == (10, 5)

    @pytest.mark.parametrize(
        "coupon",
        [
            pytest.param(
                {"ends_at": timezone.now() - timedelta(days=1)}, id="expired"
            ),
            pytest.param(
                {"min_subtotal": Money(25, "EUR")},
                id="short-of-a-minimum-the-offer-would-reach",
            ),
        ],
    )
    def test_none_while_a_coupon_blocks_the_order(self, coupon):
        shop = _offered(stackable=True)
        code = PromotionCodeFactory(
            promotion=PromotionFactory(
                trigger=PromotionTrigger.CODE, stackable=True, **coupon
            )
        )
        CartPromotionCode.objects.create(cart=shop.checkout.cart, code=code)

        quote = _quote(shop.checkout)

        assert quote["blockingCoupon"]["code"] == code.code
        assert quote["checkoutOffer"] is None

    def test_none_when_adding_it_makes_a_coupon_block_the_order(self):
        """A coupon for two units of the product does nothing now and
        refuses the order once one unit is in the cart."""
        shop = _offered(stackable=True)
        coupon = PromotionFactory(
            trigger=PromotionTrigger.CODE,
            target_scope=TargetScope.PRODUCTS,
            min_quantity=2,
        )
        coupon.products.set([shop.reward])
        CartPromotionCode.objects.create(
            cart=shop.checkout.cart,
            code=PromotionCodeFactory(promotion=coupon),
        )

        quote = _quote(shop.checkout)

        assert quote["blockingCoupon"] is None
        assert quote["checkoutOffer"] is None
        assert _add(shop.checkout, shop.reward).status_code == 201
        assert _quote(shop.checkout)["blockingCoupon"] is not None


class TestWhatItCosts:
    """The offer is looked for on every quote of an open checkout."""

    @staticmethod
    def _offers(checkout, count, **promotion):
        rewards = [_product(REWARD_PRICE) for _ in range(count)]
        for reward in rewards:
            _promotion(checkout.product, reward, **promotion)
        return rewards

    @staticmethod
    def _stock_lookups(checkout) -> int:
        with CaptureQueriesContext(connection) as queries:
            assert _offer(checkout) is None
        table = StockReservation._meta.db_table
        return sum(table in query["sql"] for query in queries)

    def test_the_stock_of_every_candidate_is_one_query(self):
        checkout = _checkout()
        for reward in self._offers(checkout, 8):
            _held_by_another_checkout(reward, reward.stock)

        assert self._stock_lookups(checkout) == 1

    def test_only_so_many_are_priced(self):
        """Each of eight products is 5.00 less by itself, as much as its
        offer gives, so none is shown; only the first ones are priced to
        learn it."""
        checkout = _checkout()
        other = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(5),
            target_scope=TargetScope.PRODUCTS,
            stackable=False,
            priority=1,
        )
        other.products.set(self._offers(checkout, 8, stackable=False))

        with patch.object(
            CheckoutOfferService, "_priced", wraps=CheckoutOfferService._priced
        ) as priced:
            assert _offer(checkout) is None

        assert priced.call_count == MAX_OFFERS_PRICED


class TestADeliveryThatCannotTakeIt:
    """One press never turns a checkout that works into a refused one."""

    def test_too_heavy(self):
        shop = _offered()
        checkout = shop.checkout
        enable_rate(checkout.country, price=SHIPPING, max_weight_grams=2000)
        checkout.product.weight = Weight(kg=1)
        checkout.product.save()
        shop.reward.weight = Weight(kg=1)
        shop.reward.save()
        assert _offer(checkout, **_choices(checkout)) is not None

        shop.reward.weight = Weight(kg=1.5)
        shop.reward.save()

        assert _offer(checkout, **_choices(checkout)) is None
        # Nothing chosen yet: the options say what they cannot carry.
        assert _offer(checkout) is not None

    def test_too_large(self):
        shop = _offered()

        def _one_product(*, kind, items):
            if len(tuple(items)) > 1:
                raise ShippingParcelTooLargeError(detail="too big")

        with patch.object(
            get_provider("flat_rate"),
            "assert_parcel_fits",
            side_effect=_one_product,
        ):
            assert _offer(shop.checkout, **_choices(shop.checkout)) is None

    def test_no_room_in_the_locker(self):
        shop = _offered()

        def _one_product(shipping, parcel_items):
            if len(tuple(parcel_items)) > 1:
                raise PickupPointUnfitError(
                    "boxnow_locker_id", "Choose another.", "too_small"
                )

        with patch.object(
            ShippingQuote,
            "_assert_pickup_point_fits",
            side_effect=_one_product,
        ):
            assert _offer(shop.checkout, **_choices(shop.checkout)) is None


class TestRandomCarts:
    """Every offer against the quote after adding its product.

    Prices repeat on purpose: with equal ones the engine's tie-breaks
    decide where a discount lands. Plain rows, no factory: the texts it
    would write are never read here and cost most of the time."""

    CARTS = 60
    PRICES = ("10.00", "10.00", "10.00", "10.00", "7.77", "3.33")

    @staticmethod
    def _random_promotion(rng, products, *, coupon=False):
        kind = rng.choice(["percent", "fixed", "pair", "pair"])
        scoped = kind == "pair" or rng.random() < 0.6
        terms = {
            "percent": {
                "benefit_type": BenefitType.PERCENTAGE,
                "benefit_value": Decimal(rng.choice([7, 10, 33])),
            },
            "fixed": {
                "benefit_type": BenefitType.FIXED_AMOUNT,
                "benefit_value": Decimal(rng.choice(["2.50", "8.00"])),
            },
            "pair": {
                "benefit_type": BenefitType.BXGY,
                "buy_quantity": 1,
                "get_quantity": 1,
                "get_discount_percent": Decimal(50),
            },
        }[kind]
        promotion = Promotion.objects.create(
            is_active=True,
            trigger=PromotionTrigger.CODE
            if coupon
            else PromotionTrigger.AUTOMATIC,
            target_scope=TargetScope.PRODUCTS if scoped else TargetScope.ORDER,
            min_subtotal=Money(rng.choice([8, 15, 30]), "EUR")
            if rng.random() < 0.3
            else None,
            min_quantity=2 if rng.random() < 0.3 else None,
            stackable=rng.random() < 0.9,
            priority=rng.randrange(3),
            **terms,
        )
        if scoped:
            promotion.products.set(rng.sample(products, 2))
        return promotion

    @staticmethod
    def _quoted(cart):
        quote = OrderQuoteService.quote(cart, user=None, email=EMAIL)
        return quote, quote.free_threshold_value.amount

    def test_the_next_quote_agrees(self):
        rng = random.Random(1342)
        products = [_product(Decimal(price)) for price in self.PRICES]
        shown = coupons_met = 0
        for number in range(self.CARTS):
            with transaction.atomic():
                *bought, reward = rng.sample(products, rng.choice([2, 3]))
                cart = Cart.objects.create()
                for product in bought:
                    CartItem.objects.create(
                        cart=cart, product=product, quantity=rng.choice([1, 2])
                    )
                offered = Promotion.objects.create(
                    is_active=True,
                    trigger=PromotionTrigger.AUTOMATIC,
                    benefit_type=BenefitType.BXGY,
                    buy_quantity=1,
                    get_quantity=1,
                    get_discount_percent=Decimal(50),
                    target_scope=TargetScope.PRODUCTS,
                    stackable=rng.random() < 0.9,
                )
                offered.products.set([bought[0]])
                offered.get_products.set([reward])
                for _ in range(rng.choice([1, 2, 3])):
                    self._random_promotion(rng, products)
                if rng.random() < 0.4:
                    code = PromotionCode.objects.create(
                        code="RANDOM",
                        promotion=self._random_promotion(
                            rng, products, coupon=True
                        ),
                    )
                    CartPromotionCode.objects.create(cart=cart, code=code)

                before, total = self._quoted(cart)
                offer = CheckoutOfferService.for_quote(
                    cart, before, user=None, email=EMAIL
                )
                if offer is not None:
                    shown += 1
                    coupons_met += cart.applied_codes.exists()
                    alone = Cart.objects.create()
                    CartItem.objects.create(
                        cart=alone, product=offer.product, quantity=1
                    )
                    CartItem.objects.create(
                        cart=cart, product=offer.product, quantity=1
                    )
                    after, new_total = self._quoted(cart)
                    assert (
                        offer.offer_price.amount,
                        offer.price.amount,
                        after.blocking_coupon,
                    ) == (
                        new_total - total,
                        self._quoted(alone)[1],
                        None,
                    ), f"cart {number}"
                transaction.set_rollback(True)
        # Enough of them to mean something.
        assert shown >= 30
        assert coupons_met >= 5


def _held_by_another_checkout(product, quantity):
    StockReservation.objects.create(
        product=product,
        quantity=quantity,
        session_id="another-cart",
        expires_at=timezone.now() + timedelta(minutes=10),
    )


class TestStock:
    @pytest.mark.parametrize(
        "change",
        [
            pytest.param({"stock": 0}, id="sold-out"),
            pytest.param({"active": False}, id="switched-off"),
            pytest.param({"is_deleted": True}, id="deleted"),
        ],
    )
    def test_a_product_that_cannot_be_bought(self, change):
        shop = _offered()
        for field, value in change.items():
            setattr(shop.reward, field, value)
        shop.reward.save()

        assert _offer(shop.checkout) is None

    def test_the_last_piece_is_in_another_checkout(self):
        shop = _offered()
        _held_by_another_checkout(shop.reward, shop.reward.stock - 1)
        assert _offer(shop.checkout) is not None

        _held_by_another_checkout(shop.reward, 1)

        assert _offer(shop.checkout) is None

    def test_sold_between_the_quote_and_the_press(self):
        shop = _offered()
        assert _offer(shop.checkout) is not None
        shop.reward.stock = 0
        shop.reward.save()

        response = _add(shop.checkout, shop.reward)

        assert response.status_code == 400
        assert response.json()["code"] == "insufficient_stock"
        assert _offer(shop.checkout) is None
