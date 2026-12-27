import uuid

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from cart.models import CartItem
from product.factories.product import ProductFactory
from product.models.product import Product
from tests.utils import TestURLFixerMixin
from user.factories.account import UserAccountFactory

User = get_user_model()


class CartItemViewSetTest(TestURLFixerMixin, APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = UserAccountFactory(num_addresses=0)
        cls.other_user = UserAccountFactory(num_addresses=0)

        cls.cart = CartFactory(user=cls.user, num_cart_items=0)
        cls.other_cart = CartFactory(user=cls.other_user, num_cart_items=0)

        cls.product1 = ProductFactory(
            active=True, num_images=0, num_reviews=0, stock=10
        )
        cls.product2 = ProductFactory(
            active=True, num_images=0, num_reviews=0, stock=5
        )

        cls.cart_item = CartItemFactory(
            cart=cls.cart, product=cls.product1, quantity=2
        )
        cls.other_cart_item = CartItemFactory(
            cart=cls.other_cart, product=cls.product2, quantity=3
        )

    def setUp(self):
        self.client.force_authenticate(user=self.user)
        self.list_url = reverse("cart-item-list")
        self.detail_url = reverse(
            "cart-item-detail", kwargs={"pk": self.cart_item.pk}
        )

    def test_list_uses_correct_serializer(self):
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("results", response.data)
        self.assertEqual(len(response.data["results"]), 1)

        item_data = response.data["results"][0]

        expected_fields = {
            "id",
            "uuid",
            "cart_id",
            "product",
            "quantity",
            "price",
            "final_price",
            "discount_value",
            "total_price",
            "total_discount_value",
            "vat_value",
            "vat_percent",
            "discount_percent",
            "price_save_percent",
            "created_at",
            "updated_at",
        }
        self.assertTrue(expected_fields.issubset(set(item_data.keys())))

    def test_list_no_n_plus_one(self):
        """Query count must not grow with the number of cart items (G0088)."""
        with CaptureQueriesContext(connection) as small:
            self.client.get(self.list_url)

        for _ in range(3):
            product = ProductFactory(
                active=True, num_images=0, num_reviews=0, stock=10
            )
            CartItemFactory(cart=self.cart, product=product, quantity=1)

        with CaptureQueriesContext(connection) as large:
            self.client.get(self.list_url)

        self.assertEqual(
            len(small),
            len(large),
            f"Query count grew from {len(small)} to {len(large)} when "
            f"cart items grew — N+1 regression.",
        )

    def test_retrieve_uses_correct_serializer(self):
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        expected_fields = {
            "id",
            "uuid",
            "cart_id",
            "product",
            "quantity",
            "price",
            "final_price",
            "discount_value",
            "total_price",
            "total_discount_value",
            "vat_value",
            "vat_percent",
            "discount_percent",
            "price_save_percent",
            "created_at",
            "updated_at",
        }
        self.assertTrue(expected_fields.issubset(set(response.data.keys())))

    def test_create_uses_correct_serializer(self):
        new_product = ProductFactory(
            active=True, num_images=0, num_reviews=0, stock=10
        )
        create_data = {
            "product": new_product.pk,
            "quantity": 3,
        }

        response = self.client.post(self.list_url, create_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        expected_fields = {
            "id",
            "uuid",
            "cart_id",
            "product",
            "quantity",
            "price",
            "final_price",
            "discount_value",
            "total_price",
            "total_discount_value",
            "vat_value",
            "vat_percent",
            "discount_percent",
            "price_save_percent",
            "created_at",
            "updated_at",
        }
        self.assertTrue(expected_fields.issubset(set(response.data.keys())))

    def test_update_uses_correct_serializer(self):
        update_data = {"quantity": 5}

        response = self.client.patch(
            self.detail_url, update_data, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        expected_fields = {
            "id",
            "uuid",
            "cart_id",
            "product",
            "quantity",
            "price",
            "final_price",
            "discount_value",
            "total_price",
            "total_discount_value",
            "vat_value",
            "vat_percent",
            "discount_percent",
            "price_save_percent",
            "created_at",
            "updated_at",
        }
        self.assertTrue(expected_fields.issubset(set(response.data.keys())))

    def test_list_cart_items(self):
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertIn("results", response.data)
        self.assertIn("count", response.data)

        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["id"], self.cart_item.id)

    def test_retrieve_cart_item(self):
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.cart_item.id)
        self.assertEqual(response.data["quantity"], self.cart_item.quantity)

    def test_only_a_new_product_is_refused_when_full(self):
        for product in ProductFactory.create_batch(
            98, num_images=0, num_reviews=0
        ):
            CartItemFactory(cart=self.cart, product=product, quantity=1)
        data = {"product": self.product2.pk, "quantity": 1}
        for quantity in (1, 2):
            response = self.client.post(self.list_url, data, format="json")
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertEqual(response.data["quantity"], quantity)

        response = self.client.patch(
            self.detail_url, {"quantity": 4}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 4)

        extra = ProductFactory(
            active=True, stock=5, num_images=0, num_reviews=0
        )
        response = self.client.post(
            self.list_url,
            {"product": extra.pk},
            format="json",
            HTTP_ACCEPT_LANGUAGE="en",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "code": "cart_line_limit",
                "limit": 100,
                "detail": "Your cart can hold up to 100 different products.",
            },
        )
        self.assertEqual(self.cart.items.count(), 100)

    def test_create_cart_item(self):
        new_product = ProductFactory(
            active=True, num_images=0, num_reviews=0, stock=10
        )
        create_data = {
            "product": new_product.pk,
            "quantity": 3,
        }

        response = self.client.post(self.list_url, create_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertTrue(
            CartItem.objects.filter(
                cart=self.cart, product=new_product, quantity=3
            ).exists()
        )

    def test_add_rejects_when_cumulative_quantity_exceeds_stock(self):
        # Cart already holds 2 of product1 (stock 10). Adding 9 would
        # stack to 11 via the F()-increment — the create serializer must
        # validate the RESULTING total, not just the incoming delta.
        create_data = {"product": self.product1.pk, "quantity": 9}

        response = self.client.post(self.list_url, create_data, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 2)

    def test_add_allows_cumulative_quantity_up_to_stock(self):
        # Cart holds 2 of product1 (stock 10); adding 8 reaches exactly
        # 10 and must be accepted.
        create_data = {"product": self.product1.pk, "quantity": 8}

        response = self.client.post(self.list_url, create_data, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 10)

    def test_a_new_line_without_a_quantity_holds_one_unit(self):
        response = self.client.post(
            self.list_url, {"product": self.product2.pk}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["quantity"], 1)
        line = CartItem.objects.get(cart=self.cart, product=self.product2)
        self.assertEqual(line.quantity, 1)

    def test_an_add_without_a_quantity_stacks_one_unit(self):
        response = self.client.post(
            self.list_url, {"product": self.product1.pk}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["quantity"], 3)
        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 3)

    def _change(self, held: int, wanted: int) -> tuple[int, str | None, int]:
        """The answer's status and code, and the units the line has then."""
        CartItem.objects.filter(pk=self.cart_item.pk).update(quantity=held)

        response = self.client.patch(
            self.detail_url, {"quantity": wanted}, format="json"
        )

        self.cart_item.refresh_from_db()
        return (
            response.status_code,
            response.json().get("code"),
            self.cart_item.quantity,
        )

    def test_a_long_line_is_lowered_and_not_raised(self):
        """A line can have more units than one write may ask for."""
        Product.objects.filter(pk=self.product1.pk).update(stock=5000)

        self.assertEqual(self._change(1998, 1500), (200, None, 1500))
        self.assertEqual(
            self._change(1998, 1999), (400, "quantity_too_large", 1998)
        )

    def test_a_line_of_a_product_not_sold_is_lowered_and_not_raised(self):
        for gone in ({"active": False}, {"active": True, "is_deleted": True}):
            with self.subTest(**gone):
                Product.objects.filter(pk=self.product1.pk).update(**gone)

                self.assertEqual(self._change(3, 2), (200, None, 2))
                self.assertEqual(
                    self._change(3, 4), (400, "product_unavailable", 3)
                )

    def test_update_cart_item(self):
        update_data = {"quantity": 5}

        response = self.client.patch(
            self.detail_url, update_data, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 5)

    def test_delete_cart_item(self):
        response = self.client.delete(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        self.assertFalse(CartItem.objects.filter(id=self.cart_item.id).exists())

    def test_cannot_access_other_user_cart_items(self):
        other_item_url = reverse(
            "cart-item-detail", kwargs={"pk": self.other_cart_item.pk}
        )

        response = self.client.get(other_item_url)
        self.assertIn(
            response.status_code,
            [status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND],
        )

    def test_cannot_update_other_user_cart_items(self):
        other_item_url = reverse(
            "cart-item-detail", kwargs={"pk": self.other_cart_item.pk}
        )

        response = self.client.patch(
            other_item_url, {"quantity": 10}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_cannot_delete_other_user_cart_items(self):
        other_item_url = reverse(
            "cart-item-detail", kwargs={"pk": self.other_cart_item.pk}
        )

        response = self.client.delete(other_item_url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_cart_item_guest_user(self):
        self.client.force_authenticate(user=None)

        guest_cart = CartFactory(user=None, num_cart_items=0)
        product = ProductFactory(
            active=True, num_images=0, num_reviews=0, stock=10
        )

        headers = {
            "HTTP_X_CART_ID": str(guest_cart.uuid),
        }

        create_data = {
            "product": product.pk,
            "quantity": 2,
        }

        response = self.client.post(
            self.list_url, create_data, format="json", **headers
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertTrue(
            CartItem.objects.filter(
                cart=guest_cart, product=product, quantity=2
            ).exists()
        )

    def test_list_guest_cart_items(self):
        self.client.force_authenticate(user=None)

        guest_cart = CartFactory(user=None, num_cart_items=1)

        headers = {
            "HTTP_X_CART_ID": str(guest_cart.uuid),
        }

        response = self.client.get(self.list_url, **headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)

    def test_filter_by_product(self):
        response = self.client.get(self.list_url, {"product": self.product1.id})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(
            response.data["results"][0]["product"]["id"], self.product1.id
        )

    def test_filter_by_quantity_range(self):
        CartItemFactory(cart=self.cart, quantity=1)
        CartItemFactory(cart=self.cart, quantity=5)

        response = self.client.get(self.list_url, {"min_quantity": 2})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        quantities = [item["quantity"] for item in response.data["results"]]
        self.assertTrue(all(q >= 2 for q in quantities))

        response = self.client.get(self.list_url, {"max_quantity": 3})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        quantities = [item["quantity"] for item in response.data["results"]]
        self.assertTrue(all(q <= 3 for q in quantities))

    def test_filter_by_product_name(self):
        self.product1.set_current_language("en")
        self.product1.name = "Test Product Name"
        self.product1.save()

        response = self.client.get(
            self.list_url, {"product_name": "Test Product"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)

    def test_ordering_by_quantity(self):
        CartItemFactory(cart=self.cart, quantity=1)
        CartItemFactory(cart=self.cart, quantity=5)

        response = self.client.get(self.list_url, {"ordering": "quantity"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        quantities = [item["quantity"] for item in response.data["results"]]
        self.assertEqual(quantities, sorted(quantities))

    def test_ordering_by_created_at_desc(self):
        response = self.client.get(self.list_url, {"ordering": "-created_at"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertGreater(len(response.data["results"]), 0)

    def test_search_by_product_name(self):
        self.product1.set_current_language("en")
        self.product1.name = "Searchable Product"
        self.product1.save()

        response = self.client.get(self.list_url, {"search": "Searchable"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)

    def test_create_with_invalid_quantity(self):
        create_data = {
            "product": self.product1.pk,
            "quantity": 0,
        }

        response = self.client.post(self.list_url, create_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_with_nonexistent_product(self):
        create_data = {
            "product": 99999,
            "quantity": 1,
        }

        response = self.client.post(self.list_url, create_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_with_invalid_quantity(self):
        update_data = {"quantity": -1}

        response = self.client.patch(
            self.detail_url, update_data, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_retrieve_nonexistent_cart_item(self):
        nonexistent_url = reverse("cart-item-detail", kwargs={"pk": 99999})

        response = self.client.get(nonexistent_url)
        self.assertIn(
            response.status_code,
            [status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND],
        )

    def test_unauthenticated_access_without_guest_headers(self):
        self.client.force_authenticate(user=None)

        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 0)

    def test_cart_item_price_calculations(self):
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        item_data = response.data
        self.assertIn("price", item_data)
        self.assertIn("final_price", item_data)
        self.assertIn("total_price", item_data)
        self.assertIn("discount_value", item_data)
        self.assertIn("vat_value", item_data)

    def test_duplicate_cart_item_handling(self):
        create_data = {
            "product": self.product1.pk,
            "quantity": 1,
        }

        response = self.client.post(self.list_url, create_data, format="json")
        self.assertIn(
            response.status_code,
            [
                status.HTTP_400_BAD_REQUEST,
                status.HTTP_201_CREATED,
            ],
        )

    # The storefront carries the suggestion-strip impression a product
    # was reached from onto the add-to-cart; the line keeps it so the
    # order line can inherit it and the engine can attach exactly.

    def test_create_stores_the_recommendation_impression(self):
        impression = uuid.uuid4()

        response = self.client.post(
            self.list_url,
            {
                "product": self.product2.pk,
                "quantity": 1,
                "recommendationImpressionId": str(impression),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        line = CartItem.objects.get(cart=self.cart, product=self.product2)
        self.assertEqual(line.recommendation_impression_id, impression)

    def test_create_without_an_impression_leaves_the_line_unattributed(self):
        response = self.client.post(
            self.list_url,
            {"product": self.product2.pk, "quantity": 1},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        line = CartItem.objects.get(cart=self.cart, product=self.product2)
        self.assertIsNone(line.recommendation_impression_id)

    def test_stacking_onto_a_line_carries_the_latest_impression(self):
        # Cart holds 2 of product1 with no attribution; the shopper now
        # reaches it through a strip and adds one more.
        impression = uuid.uuid4()

        response = self.client.post(
            self.list_url,
            {
                "product": self.product1.pk,
                "quantity": 1,
                "recommendationImpressionId": str(impression),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 3)
        self.assertEqual(
            self.cart_item.recommendation_impression_id, impression
        )

    def test_stacking_without_an_impression_keeps_the_existing_one(self):
        impression = uuid.uuid4()
        CartItem.objects.filter(pk=self.cart_item.pk).update(
            recommendation_impression_id=impression
        )

        response = self.client.post(
            self.list_url,
            {"product": self.product1.pk, "quantity": 1},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.cart_item.refresh_from_db()
        self.assertEqual(
            self.cart_item.recommendation_impression_id, impression
        )

    def test_update_stores_the_recommendation_impression(self):
        impression = uuid.uuid4()

        response = self.client.patch(
            self.detail_url,
            {"quantity": 4, "recommendationImpressionId": str(impression)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 4)
        self.assertEqual(
            self.cart_item.recommendation_impression_id, impression
        )

    def test_a_malformed_impression_id_is_rejected(self):
        response = self.client.post(
            self.list_url,
            {
                "product": self.product2.pk,
                "quantity": 1,
                "recommendationImpressionId": "not-a-uuid",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            CartItem.objects.filter(
                cart=self.cart, product=self.product2
            ).exists()
        )
