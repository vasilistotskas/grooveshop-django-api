"""A guest's cart and the checkouts made of it, for tests that order from
the same cart more than once."""

from __future__ import annotations

from decimal import Decimal

from djmoney.money import Money

from cart.models.cart import Cart
from cart.models.item import CartItem
from country.factories import CountryFactory
from order.checkout.service import CheckoutService
from order.inventory.reservations import StockReservations
from order.models.order import Order
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from tests.utils.checkout import priced
from tests.utils.legal import checkout_acceptance
from tests.utils.shipping import enable_rate

STOCK = 10


class GuestCheckout:
    """A guest cart with one line and the choices of one checkout."""

    def __init__(self):
        self.country = CountryFactory()
        enable_rate(self.country)
        self.product = ProductFactory.create(
            stock=STOCK,
            price=Money(Decimal("10.00"), "EUR"),
            discount_percent=Decimal(0),
            active=True,
            num_images=0,
            num_reviews=0,
        )
        self.cart = Cart.objects.create(user=None)
        self.item = CartItem.objects.create(
            cart=self.cart, product=self.product, quantity=1
        )
        self.viva = PayWayFactory.create_online_payment("viva_wallet")
        self.acceptance = checkout_acceptance()

    def address(self, **changes) -> dict:
        return {
            "first_name": "Maria",
            "last_name": "Papadopoulou",
            "email": "maria@example.com",
            "street": "Ermou",
            "street_number": "1",
            "city": "Athens",
            "zipcode": "10563",
            "country_id": self.country.alpha_2,
            "phone": "+306900000000",
            "shipping_kind": "home_delivery",
            **changes,
        }

    def request(self, *, pay_way=None, extra=None, **address) -> dict:
        return priced(
            legal_acceptance=self.acceptance,
            cart=self.cart,
            shipping_address=self.address(**address),
            pay_way=pay_way or self.viva,
            **(extra or {}),
        )

    def order(self, **choices) -> Order:
        return self.order_of(self.request(**choices))

    @staticmethod
    def order_of(request: dict) -> Order:
        """The order of a :meth:`request` built earlier, sent now."""
        return CheckoutService.create_order_from_cart(**request)

    def reserve(self) -> list:
        """What the storefront does before every order."""
        return StockReservations.reserve_cart_stock(
            self.cart, {self.product.pk: self.item.quantity}
        )

    def stock(self) -> int:
        self.product.refresh_from_db()
        return self.product.stock
