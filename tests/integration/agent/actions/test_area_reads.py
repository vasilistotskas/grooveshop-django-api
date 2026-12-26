"""The reads an AI app's writes need: the ids a write takes, one product
and one promotion in full, and what an order can move to.

These run the real registry (``agent.actions.areas``) through the
endpoints.
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from agent.staff import STAFF_SCOPE_PERMISSIONS
from blog.factories.category import BlogCategoryFactory
from blog.factories.tag import BlogTagFactory
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from product.factories.brand import BrandFactory
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from promotion.enum import PromotionState, PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from tag.factories.tag import TagFactory
from tag.models.tagged_item import TaggedItem
from tenant.enum import TenantMembershipRole
from tests.utils.staff_agent import StaffAgentTestCase
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory
from vat.factories import VatFactory

READS = (
    "list_blog_categories",
    "list_blog_tags",
    "list_product_categories",
    "list_product_tags",
    "list_brands",
    "list_vat_rates",
    "get_product",
    "get_order_next_statuses",
    "list_promotions",
    "get_promotion",
)


class AreaReadTestCase(StaffAgentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tenant.promotions_enabled = True
        self.tenant.save()
        switch_store_settings(PROMOTIONS_ENABLED=True, CATALOGUE_ENABLED=True)
        self.owner = self._member(TenantMembershipRole.OWNER)
        self._bearer(self.owner)

    def _call(self, name: str, body: dict[str, Any] | None = None) -> Any:
        return self.client.post(
            reverse("agent-staff-action-read", args=[name]),
            data=json.dumps(body or {}),
            content_type="application/json",
        )

    def _read(self, name: str, **body: Any) -> Any:
        response = self._call(name, body)
        self.assertEqual(
            response.status_code, status.HTTP_200_OK, response.content
        )
        return response.json()["result"]

    def _catalogue(self) -> set[str]:
        response = self.client.get(reverse("agent-staff-actions"))
        return {entry["name"] for entry in response.data["actions"]}


class GateTests(AreaReadTestCase):
    def test_the_owner_is_offered_every_read(self) -> None:
        self.assertLessEqual(set(READS), self._catalogue())

    def test_each_area_follows_its_store_feature(self) -> None:
        self.tenant.blog_enabled = False
        self.tenant.promotions_enabled = False
        self.tenant.save()
        switch_store_settings(CATALOGUE_ENABLED=False)

        self.assertEqual(
            self._catalogue() & set(READS), {"get_order_next_statuses"}
        )

    def test_each_area_needs_its_own_read_scope(self) -> None:
        self._bearer(
            self.owner,
            [s for s in STAFF_SCOPE_PERMISSIONS if s != "admin:catalog:read"],
        )

        response = self._call("list_brands")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "scope_not_granted")


class ListTests(AreaReadTestCase):
    def test_categories_come_as_a_tree_with_every_language(self) -> None:
        root = ProductCategoryFactory(active=False)
        child = ProductCategoryFactory(parent=root)
        child.set_current_language("el")
        child.name = "Παιδική"
        child.save()

        result = self._read("list_product_categories")

        self.assertEqual(result["count"], 2)
        first, second = result["results"]
        self.assertEqual(
            (first["id"], first["parentId"], first["active"]),
            (root.pk, None, False),
        )
        self.assertEqual(
            (second["id"], second["parentId"]), (child.pk, root.pk)
        )
        self.assertEqual(second["translations"]["el"], {"name": "Παιδική"})
        self.assertIn("en", second["translations"])

    def test_the_blog_lists_leave_out_switched_off_tags(self) -> None:
        category = BlogCategoryFactory()
        tag = BlogTagFactory(active=True)
        BlogTagFactory(active=False)

        categories = self._read("list_blog_categories")
        tags = self._read("list_blog_tags")

        self.assertEqual(
            [row["id"] for row in categories["results"]], [category.pk]
        )
        self.assertEqual([row["id"] for row in tags["results"]], [tag.pk])

    def test_product_tags_say_which_are_switched_off(self) -> None:
        off = TagFactory(active=False, sort_order=1)

        row = self._read("list_product_tags")["results"][0]

        self.assertEqual((row["id"], row["active"]), (off.pk, False))
        self.assertIn("label", row["translations"]["el"])

    def test_a_list_is_paged(self) -> None:
        brands = [BrandFactory(name=f"Brand {letter}") for letter in "abc"]

        result = self._read("list_brands", limit=1, offset=1)

        self.assertEqual(
            result,
            {
                "count": 3,
                "results": [{"id": brands[1].pk, "name": "Brand b"}],
            },
        )

    def test_vat_rates_come_with_their_ids(self) -> None:
        vat = VatFactory(value=24)

        result = self._read("list_vat_rates")

        self.assertIn({"id": vat.pk, "value": 24.0}, result["results"])


class TreeAndQueryTests(AreaReadTestCase):
    def test_categories_follow_the_tree_not_the_ids(self) -> None:
        first = ProductCategoryFactory()
        second = ProductCategoryFactory()
        # Made last, shown under the first.
        child = ProductCategoryFactory(parent=first)

        rows = self._read("list_product_categories")["results"]

        self.assertEqual(
            [row["id"] for row in rows], [first.pk, child.pk, second.pk]
        )

    def test_a_list_reads_its_names_in_one_query(self) -> None:
        def queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                self._read("list_product_categories")
            return len(captured.captured_queries)

        ProductCategoryFactory()
        one = queries()
        ProductCategoryFactory.create_batch(3)

        self.assertEqual(queries(), one)


class RoleAndScopeTests(AreaReadTestCase):
    def test_the_staff_role_may_read_them(self) -> None:
        self._bearer(self._member(TenantMembershipRole.STAFF))

        self.assertLessEqual(set(READS), self._catalogue())

    def test_one_read_scope_opens_one_area(self) -> None:
        for scope, names in (
            ("admin:blog:read", {"list_blog_categories", "list_blog_tags"}),
            ("admin:orders:read", {"get_order_next_statuses"}),
            (
                "admin:promotions:read",
                {"list_promotions", "get_promotion"},
            ),
        ):
            with self.subTest(scope=scope):
                self._bearer(self.owner, [scope])

                self.assertEqual(self._catalogue() & set(READS), names)


class ProductTests(AreaReadTestCase):
    def test_one_product_in_full_without_its_cost(self) -> None:
        category = ProductCategoryFactory()
        product = ProductFactory(
            category=category,
            brand=BrandFactory(),
            vat=VatFactory(value=24),
            price=Decimal("10.00"),
            cost_price=Decimal("3.33"),
            discount_percent=Decimal("10.0"),
            stock=7,
            active=False,
            num_images=1,
            num_reviews=0,
        )
        tag = TagFactory(active=True)
        TaggedItem.objects.create(tag=tag, content_object=product)

        result = self._read("get_product", product=product.pk)

        self.assertEqual(result["id"], product.pk)
        self.assertEqual(result["category"], category.pk)
        self.assertEqual(result["brand"], product.brand_id)
        self.assertEqual(result["tags"], [tag.pk])
        self.assertEqual(result["vatPercent"], 24.0)
        self.assertEqual(result["price"], 10.0)
        # 10.00 less 10%, plus 24% VAT.
        self.assertEqual(result["finalPrice"], 11.16)
        self.assertEqual((result["stock"], result["active"]), (7, False))
        self.assertEqual(len(result["imagePaths"]), 1)
        self.assertEqual(set(result["translations"]), {"el", "en"})
        # No automatic promotion: a shopper pays the final price.
        self.assertEqual(result["effectivePrice"], 11.16)
        self.assertNotIn("costPrice", result)
        self.assertNotIn("3.33", json.dumps(result))

    def test_an_automatic_promotion_is_in_the_price_a_shopper_pays(
        self,
    ) -> None:
        product = ProductFactory(
            vat=VatFactory(value=24),
            price=Decimal("10.00"),
            discount_percent=Decimal("10.0"),
            num_images=0,
            num_reviews=0,
        )
        promotion = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            target_scope=TargetScope.PRODUCTS,
            benefit_value=Decimal(20),
        )
        promotion.products.add(product)
        # Saving computes the price again, with the promotion.
        product.save()

        result = self._read("get_product", product=product.pk)

        self.assertEqual(
            (result["finalPrice"], result["effectivePrice"]), (11.16, 8.93)
        )

    def test_a_deleted_product_is_not_found(self) -> None:
        product = ProductFactory(num_images=0, num_reviews=0)
        product.delete()

        response = self._call("get_product", {"product": product.pk})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("product", response.json()["fields"])


class OrderTests(AreaReadTestCase):
    def test_only_forward_moves_are_offered(self) -> None:
        for current, offered in (
            (OrderStatus.PENDING, ["PROCESSING"]),
            (OrderStatus.SHIPPED, ["DELIVERED"]),
            (OrderStatus.RETURNED, []),
            (OrderStatus.CANCELED, []),
        ):
            # A random payment status may say the store keeps nothing of an
            # online payment, and such a pending order goes nowhere.
            order = OrderFactory(
                status=current,
                payment_status=PaymentStatus.PENDING,
                num_order_items=0,
            )

            result = self._read("get_order_next_statuses", order=order.pk)

            self.assertEqual(
                result,
                {
                    "order": order.pk,
                    "status": current.value,
                    "nextStatuses": offered,
                },
            )


class PromotionTests(AreaReadTestCase):
    def test_each_promotion_says_where_it_stands(self) -> None:
        now = timezone.now()
        day = timedelta(days=1)
        expected = {
            PromotionFactory(is_active=False).pk: PromotionState.DRAFT,
            PromotionFactory(starts_at=now + day).pk: PromotionState.SCHEDULED,
            PromotionFactory(ends_at=now - day).pk: PromotionState.ENDED,
            PromotionFactory().pk: PromotionState.LIVE,
        }

        result = self._read("list_promotions")

        self.assertEqual(
            {row["id"]: row["state"] for row in result["results"]}, expected
        )

    def test_long_lists_are_cut_and_counted(self) -> None:
        promotion = PromotionFactory()
        products = ProductFactory.create_batch(3, num_images=0, num_reviews=0)
        promotion.products.add(*products)
        products[0].delete()
        for n in range(3):
            PromotionCodeFactory(promotion=promotion, code=f"OPEN{n}")

        with override_settings(STAFF_AGENT_LIST_LIMIT=1):
            result = self._read("get_promotion", promotion=promotion.pk)

        # The deleted product is neither listed nor counted.
        self.assertEqual(
            result["products"], {"ids": [products[1].pk], "count": 2}
        )
        self.assertEqual(len(result["codes"]), 1)
        self.assertEqual(result["codeCount"], 3)

    def test_personal_codes_are_counted_never_named(self) -> None:
        promotion = PromotionFactory()
        product = ProductFactory(num_images=0, num_reviews=0)
        promotion.products.add(product)
        PromotionCodeFactory(promotion=promotion, code="OPEN10")
        PromotionCodeFactory(
            promotion=promotion,
            code="MARIA10",
            assigned_to=UserAccountFactory(),
        )
        PromotionCodeFactory(
            promotion=promotion,
            code="GUEST10",
            assigned_to_email="guest-secret@example.com",
        )

        result = self._read("get_promotion", promotion=promotion.pk)

        self.assertEqual(
            result["codes"],
            [{"code": "OPEN10", "usageLimit": None, "isActive": True}],
        )
        self.assertEqual(
            (result["codeCount"], result["personalCodeCount"]), (1, 2)
        )
        self.assertEqual(result["products"], {"ids": [product.pk], "count": 1})
        self.assertIsNone(result["minSubtotal"])
        answer = json.dumps(result)
        for secret in ("MARIA10", "GUEST10", "guest-secret@example.com"):
            self.assertNotIn(secret, answer)
