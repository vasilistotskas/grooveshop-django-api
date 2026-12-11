"""One checkout total (#577): for generated carts, the quote's total, the
order's ``amount_due``, the amount the online payment is opened for and
the order's ``pricingBreakdown`` all state one figure.

Every cart is a cross of the rules that move the total: goods above and
below the "free above X" threshold, a promotion, loyalty points, a gift
card that covers part or all of it, and a card or cash-on-delivery pay
way with a fee.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from rest_framework.test import APIClient

from b2b.factories import BusinessProfileFactory, CustomerGroupFactory
from cart.factories import CartFactory, CartItemFactory
from country.factories import CountryFactory
from giftcard.factories import GiftCardFactory
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from order.checkout.service import CheckoutService
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories import PromotionFactory
from tests.utils.checkout import priced
from tests.utils.legal import checkout_acceptance
from tests.utils.shipping import enable_rate
from user.factories import UserAccountFactory
from vat.factories import VatFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("checkout_legal_documents"),
]

THRESHOLD = Decimal("50.00")
SHIPPING = Decimal("3.00")
FEE = Decimal("2.00")

SETTINGS = {
    "PROMOTIONS_ENABLED": True,
    "LOYALTY_ENABLED": True,
    "LOYALTY_REDEMPTION_RATIO_EUR": 100.0,
    "GIFT_CARDS_ENABLED": True,
    "B2B_WHOLESALE_ENABLED": True,
}

# (goods, promotion, points, gift card, card payment, wholesale): the
# boundaries of "free above 50.00" (below, at, above; wholesale goods are
# the price less the group's 10%), a gift card that covers part and one
# that covers all, points on and off, card and cash on delivery, a
# promotion, and approved wholesale buyers. Each value meets the others
# at least once.
CARTS = [
    ("19.98", None, 0, None, False, False),
    ("19.98", "6.00", 500, "10.00", True, False),
    ("19.98", None, 0, "1000.00", False, False),
    ("45.00", None, 500, None, True, False),
    ("45.00", "6.00", 0, "10.00", False, False),
    ("45.00", None, 0, "10.00", True, False),
    ("50.00", None, 0, None, True, False),
    ("50.00", "6.00", 500, "1000.00", False, False),
    ("120.00", None, 0, "1000.00", True, False),
    ("120.00", "6.00", 500, None, False, False),
    ("120.00", None, 500, "10.00", False, False),
    ("55.56", None, 0, None, True, True),
    ("45.00", None, 0, None, False, True),
    ("120.00", "6.00", 500, "10.00", False, True),
]


@pytest.fixture(autouse=True)
def _features_on():
    with patch(
        "extra_settings.models.Setting.get",
        side_effect=lambda key, default=None: SETTINGS.get(key, default),
    ):
        yield


@pytest.fixture(autouse=True)
def _stripe_configured():
    with (
        patch(
            "tenant.credentials.stripe_credentials",
            return_value={
                "secret_key": "sk_test_dummy",
                "publishable_key": "pk_test_dummy",
                "live_mode": False,
            },
        ),
        patch(
            "pay_way.services.PayWayService.is_provider_configured",
            return_value=True,
        ),
    ):
        yield


def _cents(amount: Decimal) -> int:
    return int(amount * 100)


def _stripe_charge(client, order) -> int:
    """The cents the order's hosted Stripe checkout asks the shopper for,
    as the storefront opens it (``create_checkout_session``): the item
    line plus the shipping line Stripe adds to it."""
    sent: list[dict] = []

    def create(**params):
        sent.append(params)
        return SimpleNamespace(
            id="cs_test_1",
            url="https://checkout.stripe.test/cs_test_1",
            expires_at=int((timezone.now() + timedelta(hours=2)).timestamp()),
        )

    with (
        patch(
            "order.payments.stripe_provider.stripe.checkout.Session.create",
            create,
        ),
    ):
        response = client.post(
            reverse("order-create-checkout-session", kwargs={"pk": order.pk}),
            {
                "successUrl": "https://shop.example/ok",
                "cancelUrl": "https://shop.example/no",
            },
            format="json",
        )
    assert response.status_code == 200, response.content
    [params] = sent
    [line] = params["line_items"]
    shipping = sum(
        option["shipping_rate_data"]["fixed_amount"]["amount"]
        for option in params.get("shipping_options", [])
    )
    return line["price_data"]["unit_amount"] + shipping


@pytest.mark.parametrize(
    ("price", "promotion", "points", "gift_card", "online", "wholesale"), CARTS
)
def test_every_figure_of_a_checkout_is_one_total(
    price, promotion, points, gift_card, online, wholesale
):
    if wholesale:
        user = BusinessProfileFactory(
            approved=True,
            customer_group=CustomerGroupFactory(discount_percent=Decimal(10)),
        ).user
    else:
        user = UserAccountFactory(num_addresses=0)
    country = CountryFactory()
    enable_rate(country, price=SHIPPING, free_shipping_threshold=THRESHOLD)
    cart = CartFactory(user=user)
    cart.items.all().delete()
    CartItemFactory(
        cart=cart,
        product=ProductFactory(
            stock=10,
            price=Money(Decimal(price), "EUR"),
            discount_percent=Decimal(0),
            vat=VatFactory(value=0),
            active=True,
            num_images=0,
            num_reviews=0,
        ),
        quantity=1,
    )
    if promotion:
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(promotion),
        )
    if points:
        PointsTransaction.objects.create(
            user=user, points=points, transaction_type=TransactionType.EARN
        )
    codes = (
        [GiftCardFactory(initial_value=Money(Decimal(gift_card), "EUR")).code]
        if gift_card
        else None
    )
    pay_way = PayWayFactory(
        provider_code="stripe" if online else "",
        settlement=PaySettlement.ONLINE
        if online
        else PaySettlement.COURIER_CASH,
        active=True,
        cost=Money(FEE, "EUR"),
        free_threshold=Money(THRESHOLD, "EUR"),
    )
    address = {
        "first_name": "Eleni",
        "last_name": "Georgiou",
        "email": "eleni@example.com",
        "street": "Akadimias",
        "street_number": "3",
        "city": "Athens",
        "zipcode": "10671",
        "country_id": country.alpha_2,
        "phone": "+306900000002",
        "shipping_kind": "home_delivery",
    }
    client = APIClient()
    client.force_authenticate(user=user)

    quote = client.post(
        reverse("cart-quote"),
        {
            "pay_way_id": pay_way.id,
            "shipping_kind": "home_delivery",
            "country_id": country.alpha_2,
            "email": address["email"],
            **({"loyalty_points_to_redeem": points} if points else {}),
            **({"gift_card_codes": codes} if codes else {}),
        },
        format="json",
        HTTP_X_CART_ID=str(cart.uuid),
    )
    assert quote.status_code == 200, quote.content
    quote = quote.json()

    order = CheckoutService.create_order_from_cart(
        **priced(
            legal_acceptance=checkout_acceptance(),
            cart=cart,
            shipping_address=address,
            pay_way=pay_way,
            user=user,
            loyalty_points_to_redeem=points or None,
            gift_card_codes=codes,
        )
    )

    detail = client.get(reverse("order-detail", args=[order.pk]))
    assert detail.status_code == 200, detail.content
    breakdown = detail.json()["pricingBreakdown"]

    due = order.amount_due.amount
    assert Decimal(str(quote["amountDue"])) == due
    assert order.calculate_order_total_amount().amount == due
    assert Decimal(str(breakdown["amountDue"])) == due
    assert Decimal(str(detail.json()["amountDue"])) == due
    if online and due > 0:
        assert _stripe_charge(client, order) == _cents(due)
    # The breakdown's total is the quote's, less the points, as the order
    # states it: gift cards are payment, not a discount.
    assert Decimal(str(breakdown["grandTotal"])) == Decimal(
        str(quote["grandTotal"])
    ) - Decimal(str(quote["loyaltyDiscount"]))
    assert (
        Decimal(str(breakdown["grandTotal"]))
        - Decimal(str(breakdown["giftCardAmount"]))
        == due
    )
