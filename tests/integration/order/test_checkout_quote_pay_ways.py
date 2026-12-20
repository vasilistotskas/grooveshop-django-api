"""The pay ways a quote offers, and the budgets that guard ``POST /cart/quote``
(#635): the pay way a delivery is judged for, the cart token, the request
budget, and the guesses of gift cards and loyalty points.
"""

from __future__ import annotations

from decimal import Decimal
from urllib.parse import urlencode

import pytest
from django.urls import reverse
from djmoney.money import Money
from knox.models import get_token_model
from rest_framework import status
from rest_framework.test import APIClient

from cart.throttles import (
    CartMutationAnonThrottle,
    CartQuoteAnonThrottle,
    CartQuoteThrottle,
)
from country.factories import CountryFactory
from giftcard.factories import GiftCardFactory
from giftcard.throttles import GiftCardCodeThrottle
from loyalty.enum import TransactionType
from loyalty.factories.transaction import PointsTransactionFactory
from loyalty.services import LoyaltyService
from order.checkout.pay_way_quote import PayWayQuote
from order.checkout.quote_types import ShippingChoice
from order.exceptions import (
    PayWayNotFoundError,
    PayWayUnavailableError,
)
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory, PayWayShippingExclusionFactory
from shipping.models import ShippingProvider
from tests.utils.checkout import (
    UNQUOTED,
)
from tests.utils.checkout_quote import (
    TOTAL,
    _address,
    _checkout,
    _choices,
    _guards,
    _money,
    _post_order,
    _post_quote,
    _quote,
    _store_settings,
)
from tests.utils.legal import shown_legal_documents
from tests.utils.redis import private_cache
from user.factories import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("checkout_legal_documents"),
]


@pytest.fixture(autouse=True)
def _features_on():
    with _store_settings():
        yield


def _cash(*, active: bool = True):
    return PayWayFactory(settlement=PaySettlement.COURIER_CASH, active=active)


def _own(checkout):
    return checkout.pay_way


def _switched_off(_checkout):
    return _cash(active=False)


def _without_credentials(_checkout):
    return PayWayFactory.create_online_payment(provider_code="stripe")


def _locker_terminal(_checkout):
    return PayWayFactory.create_carrier_terminal_payment()


def _excluded_for_home_delivery(_checkout, country=None):
    """Cash the store switched off for its flat-rate home delivery."""
    pay_way = _cash()
    PayWayShippingExclusionFactory(
        pay_way=pay_way,
        shipping_provider=ShippingProvider.objects.get(code="flat_rate"),
        shipping_kind="home_delivery",
        country=country,
    )
    return pay_way


def _excluded_in_another_country(checkout):
    return _excluded_for_home_delivery(checkout, country=CountryFactory())


def _refusal_code(response) -> str:
    return response.json()["code"]


class TestOfferedPayWay:
    """``PayWayQuote.offered_pay_way``: the pay way a call names,
    or the reason the quote would not offer it. The quote and order
    creation map the two refusals to their own responses."""

    def test_order_quote_service_offered_pay_way_returns_an_offered_pay_way(
        self,
    ):
        checkout = _checkout()

        offered = PayWayQuote.offered_pay_way(
            checkout.pay_way.id, ShippingChoice.of(_choices(checkout))
        )

        assert offered == checkout.pay_way

    def test_order_quote_service_offered_pay_way_refuses_an_unknown_id(self):
        missing = PayWayFactory().id + 1000

        with pytest.raises(PayWayNotFoundError) as caught:
            PayWayQuote.offered_pay_way(missing, None)

        assert caught.value.pay_way_id == missing

    def test_order_quote_service_offered_pay_way_refuses_one_excluded_for_the_delivery(
        self,
    ):
        checkout = _checkout()
        excluded = _excluded_for_home_delivery(checkout)

        with pytest.raises(PayWayUnavailableError) as caught:
            PayWayQuote.offered_pay_way(
                excluded.id, ShippingChoice.of(_choices(checkout))
            )

        assert caught.value.pay_way_id == excluded.id

    def test_order_quote_service_offered_pay_way_refuses_one_without_credentials(
        self,
    ):
        checkout = _checkout()
        keyless = _without_credentials(checkout)

        with pytest.raises(PayWayUnavailableError):
            PayWayQuote.offered_pay_way(keyless.id, None)


class TestPayWaysAreJudgedOnce:
    """The quote and order creation accept and refuse the same pay ways:
    each asks ``PayWayQuote.offered_pay_ways``.

    Order creation had a rule of its own, which judged a home delivery
    that names no carrier by no carrier at all: it created orders with a
    pay way the quote would not list.
    """

    @pytest.mark.parametrize(
        ("pay_way_of", "delivery", "offered"),
        [
            pytest.param(_own, {}, True, id="offered"),
            pytest.param(_switched_off, {}, False, id="switched-off"),
            pytest.param(
                _without_credentials, {}, False, id="provider-without-keys"
            ),
            pytest.param(
                _locker_terminal,
                {},
                False,
                id="locker-terminal-on-a-home-delivery",
            ),
            pytest.param(
                _excluded_for_home_delivery,
                {},
                False,
                id="excluded-by-the-carrier-that-would-deliver",
            ),
            pytest.param(
                _excluded_for_home_delivery,
                {"shipping_provider_code": "flat_rate"},
                False,
                id="excluded-for-the-named-carrier",
            ),
            pytest.param(
                _excluded_in_another_country,
                {},
                True,
                id="excluded-in-another-country",
            ),
        ],
    )
    def test_the_routes_agree(self, pay_way_of, delivery, offered):
        checkout = _checkout()
        pay_way = pay_way_of(checkout)
        choices = {**_choices(checkout), **delivery}
        del choices["pay_way_id"]

        listed = {row["id"] for row in _quote(checkout, **choices)["payWays"]}
        quote = _post_quote(checkout, **choices, pay_way_id=pay_way.id)
        order = _post_order(
            checkout,
            **delivery,
            pay_way_id=pay_way.id,
            **_guards(
                quote.json()
                if quote.status_code == status.HTTP_200_OK
                else None
            ),
        )

        assert (pay_way.id in listed) is offered
        if offered:
            assert quote.status_code == status.HTTP_200_OK, quote.content
            assert order.status_code == status.HTTP_201_CREATED, order.content
            return
        for response in (quote, order):
            assert response.status_code == status.HTTP_400_BAD_REQUEST, (
                response.content
            )
            assert _refusal_code(response) == "pay_way_unavailable"

    @pytest.mark.parametrize(
        ("pay_way_of", "offered"),
        [
            pytest.param(_own, True, id="offered"),
            pytest.param(_locker_terminal, False, id="locker-terminal"),
            pytest.param(
                _excluded_for_home_delivery,
                False,
                id="excluded-by-the-carrier-that-would-deliver",
            ),
        ],
    )
    def test_an_order_without_a_kind_is_judged_as_a_home_delivery(
        self, pay_way_of, offered
    ):
        """``shippingKind`` is optional on order creation alone. An order
        without one is priced and assigned as a home delivery
        (``ShippingQuote.delivery_kind``), so its pay way is judged
        as one: the answer is the quote's for a home delivery. Judged by
        no delivery at all, it took any active pay way."""
        checkout = _checkout()
        pay_way = pay_way_of(checkout)
        body = {
            **_address(checkout),
            "pay_way_id": pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(),
        }
        del body["shipping_kind"]

        quote = _post_quote(
            checkout, **{**_choices(checkout), "pay_way_id": pay_way.id}
        )
        order = checkout.client.post(
            reverse("order-list"),
            {
                **body,
                **_guards(
                    quote.json()
                    if quote.status_code == status.HTTP_200_OK
                    else None
                ),
            },
            format="json",
            HTTP_X_CART_ID=str(checkout.cart.uuid),
        )

        if offered:
            assert quote.status_code == status.HTTP_200_OK, quote.content
            assert order.status_code == status.HTTP_201_CREATED, order.content
            created = Order.objects.get(id=order.json()["id"])
            assert created.shipping_kind == "home_delivery"
            return
        for response in (quote, order):
            assert response.status_code == status.HTTP_400_BAD_REQUEST, (
                response.content
            )
            assert _refusal_code(response) == "pay_way_unavailable"


def _cart_token(checkout) -> str:
    _auth, raw = get_token_model().objects.create(checkout.user)
    shopper = APIClient()
    shopper.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
    return shopper.post(reverse("cart-agent-token")).data["token"]


class TestCartToken:
    def test_a_token_quotes_the_owners_cart(self):
        """The shopping assistant asks anonymously, with the signed-in
        shopper's cart token: the quote is that cart's, at its owner's
        prices."""
        checkout = _checkout()
        assistant = APIClient()
        assistant.credentials(HTTP_X_CART_TOKEN=_cart_token(checkout))

        response = assistant.post(
            reverse("cart-quote"), _choices(checkout), format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _money(response.json()["amountDue"]) == TOTAL

    @pytest.mark.parametrize("points", [100, 5000])
    def test_a_token_cannot_price_the_owners_points(self, points):
        """The token names the owner without being the owner. Pricing the
        owner's points would tell its holder the balance (the refusal of
        too many points says how many there are), so points on a token
        request are refused before anything is priced."""
        checkout = _checkout()
        PointsTransactionFactory(
            user=checkout.user,
            points=137,
            transaction_type=TransactionType.EARN,
        )
        assistant = APIClient()
        assistant.credentials(HTTP_X_CART_TOKEN=_cart_token(checkout))

        response = assistant.post(
            reverse("cart-quote"),
            {**_choices(checkout), "loyalty_points_to_redeem": points},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "loyalty_requires_authentication"
        assert "137" not in response.content.decode()

    def test_another_account_holding_the_token_cannot_either(self):
        checkout = _checkout()
        PointsTransactionFactory(
            user=checkout.user,
            points=137,
            transaction_type=TransactionType.EARN,
        )
        someone_else = APIClient()
        someone_else.force_authenticate(
            user=UserAccountFactory(num_addresses=0)
        )
        someone_else.credentials(HTTP_X_CART_TOKEN=_cart_token(checkout))

        response = someone_else.post(
            reverse("cart-quote"),
            {**_choices(checkout), "loyalty_points_to_redeem": 5000},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "loyalty_requires_authentication"
        assert "137" not in response.content.decode()

    def test_the_owner_still_reads_why_their_points_are_refused(self):
        checkout = _checkout()
        PointsTransactionFactory(
            user=checkout.user,
            points=137,
            transaction_type=TransactionType.EARN,
        )

        response = _post_quote(
            checkout, **_choices(checkout), loyalty_points_to_redeem=5000
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "loyalty_redemption_invalid"
        assert "137" in response.json()["detail"]


def _private_budget(monkeypatch, throttle, rate: str) -> None:
    """Give one throttle a rate (the suite runs with none) and a counter
    of its own, so no other xdist worker shares its history."""
    monkeypatch.setattr(throttle, "rate", rate, raising=False)
    monkeypatch.setattr(throttle, "cache", private_cache(), raising=False)


class TestQuoteBudget:
    """The quote is polled: it has a budget of its own."""

    def test_quotes_do_not_spend_the_cart_write_budget(self, monkeypatch):
        _private_budget(monkeypatch, CartMutationAnonThrottle, "2/minute")
        checkout = _checkout(user=False)

        statuses = [_post_quote(checkout).status_code for _ in range(5)]

        assert statuses == [status.HTTP_200_OK] * 5

    def test_the_quote_budget_binds(self, monkeypatch):
        _private_budget(monkeypatch, CartQuoteAnonThrottle, "3/minute")
        checkout = _checkout(user=False)

        statuses = [_post_quote(checkout).status_code for _ in range(4)]

        assert statuses == [
            status.HTTP_200_OK,
            status.HTTP_200_OK,
            status.HTTP_200_OK,
            status.HTTP_429_TOO_MANY_REQUESTS,
        ]

    def test_the_gateway_is_budgeted_per_cart(self, monkeypatch, settings):
        """Guests are budgeted by ``CartQuoteAnonThrottle`` alone. The
        signed-in budget does not count them: DRF's ``UserRateThrottle``
        would, by address, and every buyer of a platform would share it."""
        settings.AGENT_GATEWAY_INTERNAL_SECRET = "gateway-secret"
        _private_budget(monkeypatch, CartQuoteAnonThrottle, "2/minute")
        _private_budget(monkeypatch, CartQuoteThrottle, "2/minute")
        polled, other = _checkout(user=False), _checkout(user=False)
        gateway = APIClient()
        gateway.credentials(HTTP_X_INTERNAL_GATEWAY="gateway-secret")

        statuses = [
            _post_quote(polled, client=gateway).status_code for _ in range(3)
        ]

        assert statuses == [
            status.HTTP_200_OK,
            status.HTTP_200_OK,
            status.HTTP_429_TOO_MANY_REQUESTS,
        ]
        assert (
            _post_quote(other, client=gateway).status_code == status.HTTP_200_OK
        )


def _post_encoded(checkout, url_name: str, data: dict, encoding: str):
    """POST ``data`` as a multipart or a url-encoded form body."""
    headers = {"HTTP_X_CART_ID": str(checkout.cart.uuid)}
    if encoding == "multipart":
        return checkout.client.post(
            reverse(url_name), data, format="multipart", **headers
        )
    return checkout.client.post(
        reverse(url_name),
        urlencode(data, doseq=True),
        content_type="application/x-www-form-urlencoded",
        **headers,
    )


def _guess(number: int) -> dict:
    return {"gift_card_codes": [f"GC-GUESS-{number:04d}"]}


class TestGiftCardGuessesAreBudgeted:
    """Every route that prices a checkout says what a gift card settles
    (or that the code is no card), so each could be used to guess codes.
    What is limited is guessing, not use: only a code new to the cart
    counts, six a minute, and sending a tried code again is free."""

    LIMIT = 6

    @pytest.fixture(autouse=True)
    def _six_a_minute(self, monkeypatch):
        _private_budget(
            monkeypatch, GiftCardCodeThrottle, f"{self.LIMIT}/minute"
        )

    def _spend_responses(self, post) -> list:
        """Try LIMIT new codes, then one more."""
        return [post(_guess(n)) for n in range(self.LIMIT + 1)]

    def _spend(self, post) -> list[int]:
        return [r.status_code for r in self._spend_responses(post)]

    def test_requoting_one_card_is_never_refused(self):
        checkout = _checkout()
        card = GiftCardFactory(initial_value=Money(Decimal("10.00"), "EUR"))
        with_card = {**_choices(checkout), "gift_card_codes": [card.code]}

        statuses = {
            _post_quote(checkout, **with_card).status_code for _ in range(20)
        }

        assert statuses == {status.HTTP_200_OK}

    def test_the_seventh_new_code_is_refused_on_the_quote(self):
        checkout = _checkout()

        statuses = self._spend(
            lambda codes: _post_quote(checkout, **_choices(checkout), **codes)
        )

        assert statuses == [status.HTTP_400_BAD_REQUEST] * self.LIMIT + [
            status.HTTP_429_TOO_MANY_REQUESTS
        ]
        # A code already tried is not a new guess, and a quote without
        # codes was never counted.
        again = _post_quote(checkout, **_choices(checkout), **_guess(0))
        assert again.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            _post_quote(checkout, **_choices(checkout)).status_code
            == status.HTTP_200_OK
        )

    def test_one_card_typed_two_ways_is_one_code(self):
        checkout = _checkout()
        spellings = ["gc-guess-0000", " GC-GUESS-0000 ", "Gc-Guess-0000"] * 3

        statuses = {
            _post_quote(
                checkout, **_choices(checkout), gift_card_codes=[code]
            ).status_code
            for code in spellings
        }

        assert statuses == {status.HTTP_400_BAD_REQUEST}
        # The three spellings spent one guess, so five fresh codes are still
        # guesses and the sixth is refused.
        fresh = [
            _post_quote(checkout, **_choices(checkout), **_guess(n)).status_code
            for n in range(1, self.LIMIT + 1)
        ]
        assert fresh == [status.HTTP_400_BAD_REQUEST] * (self.LIMIT - 1) + [
            status.HTTP_429_TOO_MANY_REQUESTS
        ]

    def test_every_new_code_of_a_request_counts(self):
        checkout = _checkout()

        def three(start: int):
            codes = [f"GC-GUESS-{n:04d}" for n in range(start, start + 3)]
            return _post_quote(
                checkout, **_choices(checkout), gift_card_codes=codes
            ).status_code

        assert [three(0), three(3)] == [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_400_BAD_REQUEST,
        ]
        assert three(6) == status.HTTP_429_TOO_MANY_REQUESTS
        # The refused codes were never tried: one of them is still new.
        assert (
            _post_quote(checkout, **_choices(checkout), **_guess(6)).status_code
            == status.HTTP_429_TOO_MANY_REQUESTS
        )

    def test_on_order_creation(self):
        checkout = _checkout()

        statuses = self._spend(
            lambda codes: _post_order(
                checkout, **codes, expected_total=UNQUOTED
            )
        )

        assert statuses == [status.HTTP_400_BAD_REQUEST] * self.LIMIT + [
            status.HTTP_429_TOO_MANY_REQUESTS
        ]
        assert (
            _post_order(
                checkout, **_guess(0), expected_total=UNQUOTED
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert not Order.objects.exists()
        assert _post_order(checkout).status_code == status.HTTP_201_CREATED

    @pytest.mark.parametrize("encoding", ["multipart", "form"])
    @pytest.mark.parametrize("route", ["quote", "order"])
    def test_a_form_body_is_counted_like_json(self, route, encoding):
        """The serializers read every code of a form or multipart body
        (repeated keys), so the budget must read them the same way: it
        takes them from the request serializer's own field."""
        checkout = _checkout()
        # A quote with no codes is never counted: its guards make the
        # order body a real one, so the order is refused for its codes.
        quote = _quote(checkout, **_choices(checkout))
        url_name, body, refusal = {
            "quote": ("cart-quote", _choices(checkout), "gift_card_invalid"),
            "order": (
                "order-list",
                {
                    **_address(checkout),
                    "pay_way_id": checkout.pay_way.id,
                    "terms_accepted": "true",
                    # A list in a form body, by its indexed keys.
                    **{
                        f"legal_documents[{index}]{key}": value
                        for index, document in enumerate(
                            shown_legal_documents()
                        )
                        for key, value in document.items()
                    },
                    "expected_cart_digest": quote["cartDigest"],
                    # A nested field in a form body, by its dotted keys.
                    **{
                        f"expected_total.{key}": value
                        for key, value in quote["expectedTotal"].items()
                    },
                },
                "invalid_gift_card",
            ),
        }[route]

        responses = self._spend_responses(
            lambda codes: _post_encoded(
                checkout, url_name, {**body, **codes}, encoding
            )
        )

        assert [r.status_code for r in responses] == [
            status.HTTP_400_BAD_REQUEST
        ] * self.LIMIT + [status.HTTP_429_TOO_MANY_REQUESTS]
        assert [_refusal_code(r) for r in responses[: self.LIMIT]] == [
            refusal
        ] * self.LIMIT
        assert not Order.objects.exists()

    @pytest.mark.parametrize("encoding", ["multipart", "form"])
    def test_every_code_of_a_form_body_counts(self, encoding):
        """Ten guesses under one repeated key are ten codes: more than
        the serializer takes (refused, nothing priced, nothing counted),
        and three at a time they spend the budget in two requests."""
        checkout = _checkout()

        def guess(numbers) -> int:
            codes = [f"GC-GUESS-{n:04d}" for n in numbers]
            return _post_encoded(
                checkout,
                "cart-quote",
                {**_choices(checkout), "gift_card_codes": codes},
                encoding,
            ).status_code

        assert guess(range(100, 110)) == status.HTTP_400_BAD_REQUEST
        assert [guess(range(3)), guess(range(3, 6))] == [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_400_BAD_REQUEST,
        ]
        assert guess(range(6, 9)) == status.HTTP_429_TOO_MANY_REQUESTS

    def test_the_routes_share_one_budget_and_one_record(self):
        """A code tried on the quote is not new to the order, and guesses
        on one route are not free on another."""
        checkout = _checkout()

        def quote(codes):
            return _post_quote(checkout, **_choices(checkout), **codes)

        assert [quote(_guess(n)).status_code for n in range(3)] == [
            status.HTTP_400_BAD_REQUEST
        ] * 3
        assert (
            _post_order(
                checkout, **_guess(0), expected_total=UNQUOTED
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert [
            _post_order(
                checkout, **_guess(n), expected_total=UNQUOTED
            ).status_code
            for n in (3, 4, 5, 6)
        ] == [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_429_TOO_MANY_REQUESTS,
        ]

    def test_two_gateway_carts_do_not_share_a_budget(self, settings):
        """Every buyer of a platform arrives from the platform's address:
        the gateway's requests are counted on their cart."""
        settings.AGENT_GATEWAY_INTERNAL_SECRET = "gateway-secret"
        one, other = _checkout(user=False), _checkout(user=False)
        gateway = APIClient()
        gateway.credentials(HTTP_X_INTERNAL_GATEWAY="gateway-secret")

        statuses = self._spend(
            lambda codes: _post_quote(
                one, client=gateway, **_choices(one), **codes
            )
        )

        assert statuses == [status.HTTP_400_BAD_REQUEST] * self.LIMIT + [
            status.HTTP_429_TOO_MANY_REQUESTS
        ]
        assert (
            _post_quote(
                other, client=gateway, **_choices(other), **_guess(99)
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

    def test_a_storefront_callers_carts_share_one(self):
        """Without the gateway's secret the caller pays, whichever cart
        the guess is made on: a new cart is not a new budget."""
        one, other = _checkout(user=False), _checkout(user=False)
        visitor = APIClient()

        def guess(cart, number: int) -> int:
            return _post_quote(
                cart, client=visitor, **_choices(cart), **_guess(number)
            ).status_code

        assert [guess(one, n) for n in range(3)] == [
            status.HTTP_400_BAD_REQUEST
        ] * 3
        assert [guess(other, n) for n in range(3, 6)] == [
            status.HTTP_400_BAD_REQUEST
        ] * 3
        assert guess(other, 6) == status.HTTP_429_TOO_MANY_REQUESTS
        assert guess(one, 7) == status.HTTP_429_TOO_MANY_REQUESTS

    def test_the_record_holds_no_code(self):
        checkout = _checkout()

        _post_quote(checkout, **_choices(checkout), **_guess(0))

        [digest] = GiftCardCodeThrottle.cache.get(
            f"gift_card_codes_seen_user:{checkout.user.pk}"
        )
        assert "GUESS" not in digest
        assert len(digest) == 64


class TestPointsWorthLessThanACent:
    """4 points at 1000 a euro are 0.004: a discount of 0.00. Redeeming
    them would spend the points for nothing, so every path refuses and
    says how many points make a cent."""

    @pytest.fixture(autouse=True)
    def _a_thousand_points_a_euro(self):
        with _store_settings(LOYALTY_REDEMPTION_RATIO_EUR=1000.0):
            yield

    def _member(self):
        checkout = _checkout()
        PointsTransactionFactory(
            user=checkout.user,
            points=100,
            transaction_type=TransactionType.EARN,
        )
        return checkout

    def test_the_quote_refuses(self):
        checkout = self._member()

        response = _post_quote(
            checkout, **_choices(checkout), loyalty_points_to_redeem=4
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["code"] == body["reason"] == "loyalty_redemption_too_small"
        assert "5" in body["detail"]

    def test_five_points_are_a_cent(self):
        checkout = self._member()

        quote = _quote(
            checkout, **_choices(checkout), loyalty_points_to_redeem=5
        )

        assert _money(quote["loyaltyDiscount"]) == Decimal("0.01")

    def test_order_creation_refuses_and_spends_nothing(self):
        checkout = self._member()

        response = _post_order(
            checkout, loyalty_points_to_redeem=4, expected_total=UNQUOTED
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["error"]["type"] == "invalid_order_data"
        assert "5" in body["fieldErrors"]["loyaltyPointsToRedeem"][0]
        assert not Order.objects.exists()
        assert LoyaltyService.get_user_balance(checkout.user) == 100
        checkout.product.refresh_from_db()
        assert checkout.product.stock == 10
