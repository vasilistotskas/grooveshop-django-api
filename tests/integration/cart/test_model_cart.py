from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import signals
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from measurement.measures import Mass

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from cart.models import Cart, CartItem
from order.accounting.taxation import split_gross
from product.factories.product import ProductFactory
from product.models.product import Product
from tests.utils.sql_locks import locked_tables
from user.factories.account import UserAccountFactory
from vat.factories import VatFactory

User = get_user_model()

pytestmark = pytest.mark.assert_english


class CartModelTestCase(TestCase):
    def setUp(self):
        # An explicit non-zero VAT rate on both products. ProductFactory
        # draws a random existing Vat row and 0 is one of the factory's
        # values, so leaving it to chance let both products land on 0%
        # — which makes total VAT and the per-unit sum both zero and
        # collapses the quantity-scaling assertion below into 0 == 0.
        vat = VatFactory(value=24)
        products = ProductFactory.create_batch(
            2, num_images=0, num_reviews=0, vat=vat
        )
        product_1: Product = products[0]
        product_2: Product = products[1]

        self.user = UserAccountFactory(num_addresses=0)
        self.cart = CartFactory(user=self.user, num_cart_items=0)
        self.cart_item_1 = CartItemFactory(
            cart=self.cart, product=product_1, quantity=2
        )
        self.cart_item_2 = CartItemFactory(
            cart=self.cart, product=product_2, quantity=3
        )

    def test_fields(self):
        self.assertEqual(self.cart.user, self.user)
        self.assertEqual(self.cart.last_activity.date(), timezone.now().date())

    def test_str_representation(self):
        expected_str = f"Cart for {self.user} - {self.cart.total_items} items - Total: {self.cart.total_price}"
        self.assertEqual(str(self.cart), expected_str)

    def test_get_items(self):
        self.assertEqual(self.cart.get_items().count(), 2)

    def test_total_price(self):
        self.cart_item_1.refresh_from_db()
        self.cart_item_2.refresh_from_db()

        expected_total_price = (
            self.cart_item_1.total_price.amount
            + self.cart_item_2.total_price.amount
        )
        self.assertEqual(self.cart.total_price.amount, expected_total_price)

    def test_total_discount_value(self):
        self.cart_item_1.refresh_from_db()
        self.cart_item_2.refresh_from_db()

        expected_total_discount = (
            self.cart_item_1.total_discount_value.amount
            + self.cart_item_2.total_discount_value.amount
        )
        self.assertEqual(
            self.cart.total_discount_value.amount, expected_total_discount
        )

    def test_total_vat_value_is_backed_out_of_what_is_paid(self):
        """VAT is the tax inside ``total_price`` — markdown included.

        The invoice backs VAT out of each (marked-down) line gross and
        rounds it to the cent line by line (``order.accounting.taxation``); the cart
        must report the same figure, and it must scale with quantity like
        every other cart total.
        """
        expected = sum(
            (
                split_gross(item.total_price.amount, Decimal(24))[1]
                for item in (self.cart_item_1, self.cart_item_2)
            ),
            Decimal(0),
        )
        self.assertEqual(self.cart.total_vat_value.amount, expected)

    def test_cart_totals_reconcile(self):
        """net + VAT == total price, with VAT backed out of the gross."""
        total = self.cart.total_price.amount
        vat = self.cart.total_vat_value.amount
        net = total - vat
        self.assertEqual(net + vat, total)
        # Each line's VAT is rounded to the cent, so the reconciliation
        # may drift by up to a cent per line (two lines here).
        self.assertAlmostEqual(
            net * Decimal("1.24"), total, delta=Decimal("0.02")
        )

    def test_total_items(self):
        expected_total_items = (
            self.cart_item_1.quantity + self.cart_item_2.quantity
        )
        self.assertEqual(self.cart.total_items, expected_total_items)

    def test_total_items_unique(self):
        self.assertEqual(self.cart.total_items_unique, 2)

    def test_total_weight_grams_sums_per_item_weight_times_quantity(self):
        """Cart property must mirror the carrier's
        ``compute_total_weight_grams`` so the live ACS quote at
        checkout matches what the voucher mint will charge — same
        helper, single source of truth.
        """
        self.cart_item_1.product.weight = Mass(g=250)
        self.cart_item_1.product.save(update_fields=["weight"])
        self.cart_item_2.product.weight = Mass(kg=1.2)
        self.cart_item_2.product.save(update_fields=["weight"])

        # 250g × 2 (item_1) + 1200g × 3 (item_2) = 4100g
        self.assertEqual(self.cart.total_weight_grams, 4100)

    def test_total_weight_grams_zero_when_weights_are_zero(self):
        """Products with zero weight contribute 0; the property never
        raises so a missing/zero weight can't block checkout."""
        self.cart_item_1.product.weight = Mass(g=0)
        self.cart_item_1.product.save(update_fields=["weight"])
        self.cart_item_2.product.weight = Mass(g=0)
        self.cart_item_2.product.save(update_fields=["weight"])

        self.assertEqual(self.cart.total_weight_grams, 0)

    def test_refresh_last_activity(self):
        # The row and the instance hold the same instant, to the
        # microsecond: one clock reading serves both.
        self.cart.refresh_last_activity()
        in_memory = self.cart.last_activity
        self.cart.refresh_from_db(fields=["last_activity"])
        self.assertEqual(in_memory, self.cart.last_activity)

    def test_refresh_last_activity_does_not_fire_save_signals(self):
        """refresh_last_activity must use UPDATE, not .save(), so that
        pre_save / post_save signals are NOT triggered."""
        pre_save_fired = []
        post_save_fired = []

        def on_pre_save(sender, instance, **kwargs):
            pre_save_fired.append(instance.pk)

        def on_post_save(sender, instance, created, **kwargs):
            post_save_fired.append(instance.pk)

        signals.pre_save.connect(on_pre_save, sender=type(self.cart))
        signals.post_save.connect(on_post_save, sender=type(self.cart))
        try:
            self.cart.refresh_last_activity()
        finally:
            signals.pre_save.disconnect(on_pre_save, sender=type(self.cart))
            signals.post_save.disconnect(on_post_save, sender=type(self.cart))

        self.assertEqual(
            pre_save_fired,
            [],
            "pre_save must not fire during refresh_last_activity",
        )
        self.assertEqual(
            post_save_fired,
            [],
            "post_save must not fire during refresh_last_activity",
        )


class GuestCartModelTestCase(TestCase):
    def setUp(self):
        products = ProductFactory.create_batch(2, num_images=0, num_reviews=0)
        product_1: Product = products[0]
        product_2: Product = products[1]

        self.cart = CartFactory(user=None, num_cart_items=0)
        self.cart_item_1 = CartItemFactory(
            cart=self.cart, product=product_1, quantity=2
        )
        self.cart_item_2 = CartItemFactory(
            cart=self.cart, product=product_2, quantity=3
        )

    def test_fields(self):
        self.assertIsNone(self.cart.user)
        self.assertEqual(self.cart.last_activity.date(), timezone.now().date())

    def test_str_representation(self):
        expected_str = f"Guest cart {self.cart.id} - {self.cart.total_items} items - Total: {self.cart.total_price}"
        self.assertEqual(str(self.cart), expected_str)

    def test_get_items(self):
        self.assertEqual(self.cart.get_items().count(), 2)

    def test_total_items(self):
        expected_total_items = (
            self.cart_item_1.quantity + self.cart_item_2.quantity
        )
        self.assertEqual(self.cart.total_items, expected_total_items)

    def test_total_items_unique(self):
        self.assertEqual(self.cart.total_items_unique, 2)

    def test_create_guest_cart(self):
        cart = Cart.objects.create()
        self.assertIsNotNone(cart)
        self.assertIsNone(cart.user)

    def test_add_item_to_guest_cart(self):
        cart = Cart.objects.create()
        product = ProductFactory(num_images=0, num_reviews=0)
        cart_item = CartItem.objects.create(
            cart=cart, product=product, quantity=3
        )
        self.assertEqual(cart_item.quantity, 3)
        self.assertEqual(cart_item.product, product)
        self.assertIsNone(cart_item.cart.user)


@pytest.mark.django_db
class TestTakeLines:
    def _cart_with(self, *quantities):
        cart = CartFactory(num_cart_items=0)
        products = ProductFactory.create_batch(
            len(quantities), num_images=0, num_reviews=0
        )
        for product, quantity in zip(products, quantities, strict=True):
            CartItem.objects.create(
                cart=cart, product=product, quantity=quantity
            )
        return cart, products

    def test_takes_units_and_keeps_what_the_shopper_added(self):
        cart, (kept, taken, untouched) = self._cart_with(5, 2, 1)

        deleted = cart.take_lines({kept.pk: 3, taken.pk: 2})

        assert deleted is False
        assert dict(
            CartItem.objects.filter(cart=cart).values_list(
                "product_id", "quantity"
            )
        ) == {kept.pk: 2, untouched.pk: 1}

    def test_a_line_loses_at_most_what_it_holds(self):
        cart, (product,) = self._cart_with(1)
        other = ProductFactory(num_images=0, num_reviews=0)

        deleted = cart.take_lines({product.pk: 4, other.pk: 1})

        assert deleted is True
        assert not Cart.objects.filter(pk=cart.pk).exists()

    def test_nothing_to_take_keeps_a_cart_with_lines(self):
        cart, _ = self._cart_with(2)

        assert cart.take_lines({}) is False
        assert CartItem.objects.get(cart=cart).quantity == 2

    def test_a_prefetched_cart_it_empties_is_deleted(self):
        cart, (product,) = self._cart_with(2)
        cart = Cart.objects.prefetch_related("items").get(pk=cart.pk)
        assert len(cart.items.all()) == 1

        assert cart.take_lines({product.pk: 2}) is True
        assert not Cart.objects.filter(pk=cart.pk).exists()

    def test_nothing_to_take_deletes_an_empty_cart(self):
        cart = CartFactory(num_cart_items=0)

        assert cart.take_lines({}) is True
        assert not Cart.objects.filter(pk=cart.pk).exists()

    def test_locks_no_cart_item_row(self):
        """The caller holds the cart's row lock, so taking lines locks no
        line row."""
        cart, (kept, taken) = self._cart_with(5, 2)

        with CaptureQueriesContext(connection) as capture:
            deleted = cart.take_lines({kept.pk: 3, taken.pk: 2})

        assert deleted is False
        line_locks = [
            query["sql"]
            for query in capture.captured_queries
            if "cart_cartitem" in locked_tables(query["sql"])
        ]
        assert line_locks == []
