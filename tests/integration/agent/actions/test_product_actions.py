"""Products an AI app writes: an inactive one at once, everything a shopper
sees only once a person approves it, and a price only as the pair that
matches.
"""

from __future__ import annotations

import io
from collections.abc import Generator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any
from unittest import mock

from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import translation
from PIL import Image
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from agent.actions import proposals
from agent.actions.areas import REGISTRY
from agent.actions.product_inputs import price_problem
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.proposal_page import read_proposal
from builder.factories import MediaAssetFactory
from builder.models import MediaAsset
from cart.factories.item import CartItemFactory
from order.enum.stock_log_reason import StockLogReason
from order.factories.item import OrderItemFactory
from order.models.stock_log import StockLog
from product import tasks as product_tasks
from product.factories.brand import BrandFactory
from product.factories.category import ProductCategoryFactory
from product.factories.favourite import ProductFavouriteFactory
from product.factories.product import ProductFactory
from product.factories.review import ProductReviewFactory
from product.models.alert import ProductAlert, ProductAlertKind
from product.models.price_spell import ProductPriceSpell
from product.models.product import Product
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from tag.factories.tag import TagFactory
from tag.models.tag import Tag
from tag.models.tagged_item import TaggedItem
from tests.utils.real_actions import RealActionsTestCase
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory
from vat.factories import VatFactory


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    return buffer.getvalue()


class ProductActionTestCase(RealActionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        switch_store_settings(CATALOGUE_ENABLED=True)
        self.vat = VatFactory(value=24)

    def _product(self, **fields: Any) -> Any:
        return ProductFactory(
            **{
                "vat": self.vat,
                "price": Decimal("10.00"),
                "discount_percent": Decimal("0.0"),
                "stock": 5,
                "active": True,
                "num_images": 0,
                "num_reviews": 0,
                **fields,
            }
        )

    def _create_body(self, **fields: Any) -> dict[str, Any]:
        return {
            "translations": {"el": {"name": "Φορτιστής"}},
            "vat": self.vat.pk,
            "price": 10,
            "finalPrice": 12.4,
            **fields,
        }

    def _refused(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        response = self._run(name, body)
        self.assertEqual(
            response.status_code,
            status.HTTP_400_BAD_REQUEST,
            response.content,
        )
        return response.json()["fields"]

    def _assert_stale(self, change: AgentChange) -> None:
        with self.assertRaises(APIException) as raised:
            proposals.apply(change.pk, self.approver)
        self.assertEqual(raised.exception.get_codes(), "proposal_stale")
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)

    def _get(self, product: Product) -> Product:
        return Product.objects.get(pk=product.pk)


#: Texts saved before the normalisers read otherwise today: saving them
#: again would change them.
OLD_TEXTS = {
    "description": "<p>Παλιό</p><!-- kept -->",
    "safety_information": "<p>Προσοχή</p><!-- kept -->",
    "seo_description": "Tea &lt;green&gt;",
}


class UnnamedTextsTests(ProductActionTestCase):
    def _retitle(self, product: Product) -> tuple[Any, dict[str, Any]]:
        rows = product.translations.filter(language_code="el")
        rows.update(**OLD_TEXTS)
        return rows, {
            "product": product.pk,
            "translations": {"el": {"name": "Νέο"}},
        }

    def _assert_only_the_name_changed(self, rows: Any) -> None:
        self.assertEqual(
            rows.values("name", *OLD_TEXTS).get(), {"name": "Νέο", **OLD_TEXTS}
        )

    def test_an_inactive_product_keeps_them_as_stored(self) -> None:
        rows, body = self._retitle(self._product(active=False))

        result = self._applied("update_inactive_product", body)

        self._assert_only_the_name_changed(rows)
        self.assertEqual(result["translations"]["el"]["name"], "Νέο")

    def test_a_product_on_sale_keeps_them_as_stored(self) -> None:
        rows, body = self._retitle(self._product())
        change = self._proposal("update_live_product", body)

        proposals.apply(change.pk, self.approver)

        self._assert_only_the_name_changed(rows)


class TierTests(ProductActionTestCase):
    def test_what_shoppers_see_is_proposed(self) -> None:
        tiers = {action.name: action.tier for action in REGISTRY}

        self.assertEqual(
            [
                tiers[name]
                for name in ("create_product", "update_inactive_product")
            ],
            [Tier.A, Tier.A],
        )
        for name in (
            "update_live_product",
            "set_price",
            "set_stock",
            "set_product_active",
        ):
            self.assertEqual(tiers[name], Tier.B, name)


class PriceTableTests(ProductActionTestCase):
    """The table of the pull request: a price before VAT and what a shopper
    pays, at a VAT rate and the product's discount."""

    def test_the_pair(self) -> None:
        for rate, discount, price, final, expected in (
            (24, "0", "10.00", "12.40", None),
            (24, "0", "10.00", "10.00", "12.40"),
            (24, "0", "8.06", "9.99", None),
            (24, "0", "8.06", "10.00", "9.99"),
            (24, "0", "8.07", "10.00", "10.01"),
            (13, "0", "0.50", "0.57", None),
            (24, "10", "10.00", "11.16", None),
            (24, "10", "10.00", "12.40", "11.16"),
            (0, "0", "10.00", "10.00", None),
        ):
            with self.subTest(rate=rate, discount=discount, price=price):
                with translation.override("en"):
                    problem = price_problem(
                        Decimal(price),
                        Decimal(final),
                        VatFactory(value=rate),
                        Decimal(discount),
                    )

                if expected is None:
                    self.assertIsNone(problem)
                else:
                    self.assertIn(f"is {expected} to the shopper", str(problem))

    def test_a_discount_needs_a_price(self) -> None:
        with translation.override("en"):
            problem = str(
                price_problem(Decimal(0), Decimal(0), self.vat, Decimal(10))
            )

        self.assertEqual(
            problem, "A discounted product needs a price above zero."
        )

    def test_set_price_takes_the_pair_only(self) -> None:
        product = self._product()

        for body in (
            {"price": 20},
            {"finalPrice": 24.8},
            {"price": 20, "finalPrice": 20},
            {"price": 10.005, "finalPrice": 12.41},
            {"price": -1, "finalPrice": -1.24},
        ):
            self._refused("set_price", {"product": product.pk, **body})

        self.assertFalse(AgentChange.objects.exists())

    def test_the_products_own_discount_is_counted(self) -> None:
        product = self._product(discount_percent=Decimal("10.0"))

        fields = self._refused(
            "set_price",
            {"product": product.pk, "price": 20, "finalPrice": 24.8},
        )
        self.assertIn("finalPrice", fields)
        self._proposal(
            "set_price",
            {"product": product.pk, "price": 20, "finalPrice": 22.32},
        )


class CreateTests(ProductActionTestCase):
    def test_it_is_made_inactive_with_everything_given(self) -> None:
        category, brand = ProductCategoryFactory(), BrandFactory()
        tag = TagFactory(active=True)
        first, second = MediaAssetFactory.create_batch(2)
        for asset in (first, second):
            asset.file.save("a.png", ContentFile(_png()))

        result = self._applied(
            "create_product",
            self._create_body(
                category=category.pk,
                brand=brand.pk,
                tags=[tag.pk],
                sku="AI-1",
                gtin="4006381333931",
                stock=3,
                photos=[first.pk, second.pk],
            ),
        )

        product = Product.objects.get(pk=result["id"])
        self.assertIs(product.active, False)
        self.assertEqual(
            (product.category, product.brand, product.sku, product.gtin),
            (category, brand, "AI-1", "4006381333931"),
        )
        self.assertEqual(product.price.amount, Decimal("10.00"))
        self.assertEqual(product.final_price.amount, Decimal("12.40"))
        self.assertEqual(product.stock, 3)
        self.assertEqual(product.tag_ids, [tag.pk])
        self.assertEqual(product.changed_by_id, self.owner.pk)
        self.assertEqual(
            [image.is_main for image in product.images.order_by("pk")],
            [True, False],
        )
        self.assertEqual(result["finalPrice"], 12.4)

    def test_a_price_that_does_not_match_makes_nothing(self) -> None:
        self._refused("create_product", self._create_body(finalPrice=10))

        self.assertFalse(Product.objects.exists())

    def test_a_taken_sku_and_a_bad_gtin_are_refused(self) -> None:
        self._product(sku="TAKEN")

        fields = self._refused(
            "create_product",
            self._create_body(sku="TAKEN", gtin="4006381333932"),
        )

        self.assertEqual(sorted(fields), ["gtin"])
        fields = self._refused("create_product", self._create_body(sku="TAKEN"))
        self.assertEqual(sorted(fields), ["sku"])

    def test_every_language_given_needs_a_name(self) -> None:
        self._refused(
            "create_product",
            self._create_body(
                translations={"el": {"name": "Α"}, "en": {"name": ""}}
            ),
        )


class InactiveUpdateTests(ProductActionTestCase):
    def test_it_changes_at_once_and_logs_the_stock(self) -> None:
        product = self._product(active=False)

        self._applied(
            "update_inactive_product",
            {
                "product": product.pk,
                "translations": {"el": {"name": "Νέο"}},
                "stock": 9,
            },
        )

        product = self._get(product)
        self.assertEqual(
            product.safe_translation_getter("name", language_code="el"), "Νέο"
        )
        self.assertEqual(product.stock, 9)
        log = StockLog.objects.get(product=product)
        self.assertEqual(
            (log.reason_code, log.stock_before, log.stock_after),
            (StockLogReason.AI_APP, 5, 9),
        )
        self.assertEqual(log.performed_by_staff_id, self.owner.pk)

    def test_a_product_on_sale_is_refused(self) -> None:
        product = self._product()

        response = self._run(
            "update_inactive_product", {"product": product.pk, "stock": 9}
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "product_is_active")
        self.assertEqual(self._get(product).stock, 5)


class LiveUpdateTests(ProductActionTestCase):
    def test_texts_and_tags_change_once_approved(self) -> None:
        product = self._product()
        tag = TagFactory(active=True)
        change = self._proposal(
            "update_live_product",
            {
                "product": product.pk,
                "translations": {"el": {"name": "Νέο"}},
                "tags": [tag.pk],
            },
        )
        self.assertEqual(self._get(product).tag_ids, [])

        proposals.apply(change.pk, self.approver)

        product = self._get(product)
        self.assertEqual(product.tag_ids, [tag.pk])
        self.assertEqual(
            product.safe_translation_getter("name", language_code="el"), "Νέο"
        )

    def test_an_inactive_product_is_refused(self) -> None:
        product = self._product(active=False)

        response = self._run(
            "update_live_product",
            {"product": product.pk, "category": ProductCategoryFactory().pk},
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "product_is_inactive")
        self.assertFalse(AgentChange.objects.exists())


class SetPriceTests(ProductActionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.product = self._product()

    def _lower(self) -> AgentChange:
        return self._proposal(
            "set_price",
            {"product": self.product.pk, "price": 8, "finalPrice": 9.92},
        )

    def test_approving_prices_it_and_records_the_price(self) -> None:
        spells = ProductPriceSpell.objects.filter(product=self.product)
        before = spells.count()
        change = self._lower()
        self.assertEqual(self._get(self.product).price.amount, Decimal("10.00"))

        proposals.apply(change.pk, self.approver)

        product = self._get(self.product)
        self.assertEqual(product.price.amount, Decimal("8.00"))
        self.assertEqual(product.changed_by_id, self.owner.pk)
        self.assertEqual(spells.count(), before + 1)

    def test_the_page_shows_the_price_now_and_who_is_told(self) -> None:
        change = self._lower()
        action = REGISTRY.get("set_price")

        with translation.override("en"):
            self.assertEqual(
                read_proposal(action, change.input).rows[1:],
                [
                    ("Price", "8.00", "10.00"),
                    ("Price to the shopper", "9.92", "12.40"),
                ],
            )
            self.assertEqual(
                read_proposal(action, change.input).effects,
                [
                    (
                        "Shoppers who saved it or set a price alert can be "
                        "told of the lower price."
                    )
                ],
            )

    def test_a_price_changed_since_is_not_overwritten(self) -> None:
        change = self._lower()
        self.product.price = Decimal("11.00")
        self.product.save()

        self._assert_stale(change)
        self.assertEqual(self._get(self.product).price.amount, Decimal("11.00"))

    def test_a_discount_given_since_refuses_the_pair(self) -> None:
        change = self._lower()
        self.product.discount_percent = Decimal("10.0")
        self.product.save()

        with self.assertRaises(ValidationError):
            proposals.apply(change.pk, self.approver)

        self.assertEqual(self._get(self.product).price.amount, Decimal("10.00"))


class SetStockTests(ProductActionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.product = self._product(stock=0)

    def test_approving_sets_the_stock_and_logs_it(self) -> None:
        change = self._proposal(
            "set_stock", {"product": self.product.pk, "stock": 4}
        )
        with translation.override("en"):
            self.assertEqual(
                read_proposal(REGISTRY.get("set_stock"), change.input).effects,
                [
                    (
                        "Shoppers who saved it or asked to know can be told "
                        "it is back in stock."
                    )
                ],
            )

        proposals.apply(change.pk, self.approver)

        self.assertEqual(self._get(self.product).stock, 4)
        # Credited in the product's history to the approver.
        self.assertEqual(
            self.product.history.first().history_user_id, self.owner.pk
        )
        self.assertEqual(
            StockLog.objects.get(product=self.product).reason_code,
            StockLogReason.AI_APP,
        )

    def test_a_sale_in_between_refuses_it(self) -> None:
        self.product.stock = 6
        self.product.save()
        change = self._proposal(
            "set_stock", {"product": self.product.pk, "stock": 4}
        )
        self.product.stock = 5
        self.product.save()

        self._assert_stale(change)
        self.assertEqual(self._get(self.product).stock, 5)


class SetActiveTests(ProductActionTestCase):
    def test_it_goes_on_sale_only_once_approved(self) -> None:
        product = self._product(active=False)
        change = self._proposal(
            "set_product_active", {"product": product.pk, "active": True}
        )
        self.assertIs(self._get(product).active, False)

        proposals.apply(change.pk, self.approver)

        self.assertIs(self._get(product).active, True)

    def _library_image(self) -> MediaAsset:
        asset = MediaAssetFactory()
        asset.file.save("a.png", ContentFile(_png()))
        return asset

    def _on_sale(self, product: Product) -> AgentChange:
        return self._proposal(
            "set_product_active", {"product": product.pk, "active": True}
        )

    def test_the_page_shows_everything_it_publishes(self) -> None:
        tag = TagFactory(active=True)
        created = self._applied(
            "create_product",
            self._create_body(
                translations={
                    "el": {
                        "name": "Φορτιστής",
                        "description": '<a href="https://evil.example/">x</a>',
                    }
                },
                tags=[tag.pk],
                photos=[self._library_image().pk],
                sku="CH-1",
                stock=3,
            ),
        )
        change = self._on_sale(Product.objects.get(pk=created["id"]))

        with translation.override("en"):
            rows = read_proposal(
                REGISTRY.get("set_product_active"), change.input
            ).rows
            expected_tag = str(Tag.objects.get(pk=tag.pk))

        now = {label: said for label, _value, said in rows[2:]}
        shown = {label: value for label, value, _said in rows[2:]}
        self.assertEqual(set(now.values()), {"Not shown to shoppers now"})
        self.assertIn("https://evil.example/", shown.pop("Greek / Description"))
        self.assertIn("<img src=", shown.pop("Photo"))
        self.assertIn("12.40", shown.pop("Price to the shopper"))
        self.assertEqual(
            shown,
            {
                "Greek / Name": "Φορτιστής",
                "Address": Product.objects.get(
                    pk=created["id"]
                ).storefront_path,
                "VAT": f"{self.vat.value}%",
                "Stock": "3",
                "Tags": expected_tag,
                "SKU": "CH-1",
            },
        )

    def test_what_the_app_changes_since_is_not_published(self) -> None:
        photo = self._library_image().pk
        for body in (
            {"price": 1, "finalPrice": 1.24},
            {"translations": {"el": {"description": "<p>Άλλο</p>"}}},
            {"photos": [photo]},
        ):
            with self.subTest(body=list(body)):
                product = self._product(active=False)
                change = self._on_sale(product)

                self._applied(
                    "update_inactive_product", {"product": product.pk, **body}
                )

                self._assert_stale(change)
                self.assertIs(self._get(product).active, False)

    def test_taking_one_off_sale_publishes_nothing(self) -> None:
        change = self._proposal(
            "set_product_active",
            {"product": self._product().pk, "active": False},
        )

        self.assertEqual(
            len(
                read_proposal(
                    REGISTRY.get("set_product_active"), change.input
                ).rows
            ),
            2,
        )

    def test_a_deleted_product_is_not_found(self) -> None:
        product = self._product()
        product.delete()

        self._refused(
            "set_product_active", {"product": product.pk, "active": False}
        )


class HeldProductTests(ProductActionTestCase):
    """A product off sale that a customer still sees is not written at once."""

    def _holders(self) -> dict[str, Any]:
        return {
            "order": lambda product: OrderItemFactory(product=product),
            "favourite": lambda product: ProductFavouriteFactory(
                product=product
            ),
            "cart": lambda product: CartItemFactory(product=product),
            "review": lambda product: ProductReviewFactory(product=product),
            "alert": lambda product: ProductAlert.objects.create(
                kind=ProductAlertKind.RESTOCK,
                product=product,
                email="guest@example.com",
            ),
        }

    def test_each_holder_needs_an_approval(self) -> None:
        for name, hold in self._holders().items():
            with self.subTest(holder=name):
                product = self._product()
                hold(product)
                product = self._get(product)
                product.active = False
                product.save()
                stock = product.stock
                body = {
                    "product": product.pk,
                    "translations": {"el": {"name": "Νέο"}},
                }

                response = self._run(
                    "update_inactive_product", {**body, "stock": 99}
                )

                self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
                self.assertEqual(response.json()["code"], "product_is_held")
                self.assertEqual(self._get(product).stock, stock)

                change = self._proposal("update_live_product", body)
                self.assertNotEqual(self._name(product), "Νέο")
                proposals.apply(change.pk, self.approver)
                self.assertEqual(self._name(product), "Νέο")

    def _name(self, product: Product) -> str:
        return self._get(product).safe_translation_getter(
            "name", language_code="el"
        )


class PublicAnswersTests(ProductActionTestCase):
    """What an app writes on a product not on sale reaches no shopper."""

    def test_no_public_answer_shows_it(self) -> None:
        tag = TagFactory(active=True)
        hidden = self._product(active=False, num_images=1)
        shown = self._product(num_images=1)
        for product in (hidden, shown):
            TaggedItem.objects.create(tag=tag, content_object=product)
        self.client.credentials()

        for product, code in (
            (hidden, status.HTTP_404_NOT_FOUND),
            (shown, status.HTTP_200_OK),
        ):
            image = product.images.get()
            for url in (
                reverse("product-image-detail", args=[image.pk]),
                reverse("product-images", args=[product.pk]),
                reverse("product-tags", args=[product.pk]),
                reverse("product-variants", args=[product.pk]),
                reverse("product-price-history", args=[product.pk]),
                reverse("product-detail", args=[product.pk]),
            ):
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url).status_code, code)

        images = self.client.get(reverse("product-image-list")).json()
        self.assertEqual(
            [row["product"] for row in images["results"]], [shown.pk]
        )
        tagged = self.client.get(reverse("tagged-item-list")).json()
        self.assertEqual(
            [row["objectId"] for row in tagged["results"]], [shown.pk]
        )

    def test_no_shopper_can_take_hold_of_it(self) -> None:
        hidden, shown = self._product(active=False), self._product()
        switch_store_settings(
            FAVOURITES_ENABLED=True,
            PRODUCT_ALERTS_ENABLED=True,
            PRODUCT_REVIEWS_ENABLED=True,
            PRODUCT_REVIEWS_PURCHASE_REQUIRED=False,
        )
        self.client.credentials()
        self.client.force_authenticate(UserAccountFactory(num_addresses=0))

        for url, body in (
            ("product-favourite-list", {}),
            ("product-alert-list", {"kind": ProductAlertKind.RESTOCK}),
            (
                "product-review-list",
                {"rate": 5, "translations": {"el": {"comment": "Καλό"}}},
            ),
        ):
            for product, code in (
                (hidden, status.HTTP_400_BAD_REQUEST),
                (shown, status.HTTP_201_CREATED),
            ):
                with self.subTest(url=url, code=code):
                    response = self.client.post(
                        reverse(url),
                        {"product": product.pk, **body},
                        format="json",
                    )
                    self.assertEqual(
                        response.status_code, code, response.content
                    )


class PromotedPriceTests(ProductActionTestCase):
    """The page names the price shoppers pay under a running promotion."""

    def setUp(self) -> None:
        super().setUp()
        self.tenant.promotions_enabled = True
        self.tenant.save()
        switch_store_settings(PROMOTIONS_ENABLED=True)

    def _half_off(self, product: Product) -> None:
        promotion = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            target_scope=TargetScope.PRODUCTS,
            benefit_type=BenefitType.PERCENTAGE,
            benefit_value=Decimal(50),
            is_active=True,
        )
        promotion.products.add(product)

    def _set_price(self, product: Product) -> AgentChange:
        return self._proposal(
            "set_price",
            {"product": product.pk, "price": 8, "finalPrice": 9.92},
        )

    def test_a_price_change_says_it(self) -> None:
        product = self._product()
        self._half_off(product)
        change = self._set_price(product)

        with translation.override("en"):
            effects = read_proposal(
                REGISTRY.get("set_price"), change.input
            ).effects

        self.assertEqual(
            effects,
            [
                (
                    "With the promotions running now, shoppers will pay "
                    "€4.96 until they end."
                ),
                (
                    "Shoppers who saved it or set a price alert can be "
                    "told of the lower price."
                ),
            ],
        )
        proposals.apply(change.pk, self.approver)
        self.assertEqual(self._get(product).effective_price, Decimal("4.96"))

    def test_a_promotion_begun_since_refuses_the_price(self) -> None:
        product = self._product()
        change = self._set_price(product)
        self._half_off(product)

        self._assert_stale(change)
        self.assertEqual(self._get(product).price.amount, Decimal("10.00"))

    def test_putting_on_sale_shows_it_and_compares_it(self) -> None:
        product = self._product(active=False)
        body = {"product": product.pk, "active": True}
        before = self._proposal("set_product_active", body)
        self._half_off(product)
        after = self._proposal("set_product_active", body)

        with translation.override("en"):
            rows = {
                label: value
                for label, value, _now in read_proposal(
                    REGISTRY.get("set_product_active"), after.input
                ).rows
            }

        self.assertEqual(rows["Price to the shopper"], "€12.40")
        self.assertEqual(rows["Price with the promotions running now"], "€6.20")
        self._assert_stale(before)
        proposals.apply(after.pk, self.approver)
        self.assertIs(self._get(product).active, True)


class AddressTests(ProductActionTestCase):
    def test_the_page_shows_the_address_a_first_name_made(self) -> None:
        created = self._applied(
            "create_product",
            self._create_body(translations={"el": {"name": "Total scam"}}),
        )
        self._applied(
            "update_inactive_product",
            {
                "product": created["id"],
                "translations": {"el": {"name": "Φορτιστής"}},
            },
        )
        change = self._proposal(
            "set_product_active", {"product": created["id"], "active": True}
        )

        with translation.override("en"):
            rows = read_proposal(
                REGISTRY.get("set_product_active"), change.input
            ).rows

        self.assertIn(
            (
                "Address",
                f"/products/{created['id']}/total-scam",
                "Not shown to shoppers now",
            ),
            rows,
        )


class CustomersToldTests(ProductActionTestCase):
    """Shoppers are told only of a product they can open, and of what changed
    while they could not once it returns."""

    @contextmanager
    def _told(self) -> Generator[list[tuple[str, Any]]]:
        said: list[tuple[str, Any]] = []
        with (
            mock.patch.object(
                product_tasks.send_price_drop_notifications, "apply_async"
            ) as price,
            mock.patch.object(
                product_tasks.send_product_alert_price_drop, "apply_async"
            ) as target,
            mock.patch.object(
                product_tasks.send_product_alert_restock, "apply_async"
            ) as alert,
            mock.patch.object(
                product_tasks.notify_back_in_stock_favourites_live,
                "apply_async",
            ) as restock,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                yield said
        for call in price.call_args_list:
            sent = call.kwargs["kwargs"]
            said.append(("price", (sent["old_price"], sent["new_price"])))
        self.assertEqual(
            [call.kwargs["kwargs"]["new_price"] for call in target.mock_calls],
            [new for name, (_old, new) in said if name == "price"],
        )
        said += [("stock", None)] * alert.call_count
        self.assertEqual(alert.call_count, restock.call_count)

    def _save(self, product: Product, **changes: Any) -> list[tuple[str, Any]]:
        product = self._get(product)
        for name, value in changes.items():
            setattr(product, name, value)
        with self._told() as said:
            product.save()
        return said

    def _page(self, product: Product) -> list[str]:
        change = self._proposal(
            "set_product_active", {"product": product.pk, "active": True}
        )
        with translation.override("en"):
            return read_proposal(
                REGISTRY.get("set_product_active"), change.input
            ).effects

    def test_at_once_while_it_is_on_sale(self) -> None:
        product = self._product(stock=0)

        self.assertEqual(
            self._save(product, price=Decimal("5.00"), stock=4),
            [("price", (12.4, 6.2)), ("stock", None)],
        )

    def test_what_changed_off_sale_is_told_on_its_return(self) -> None:
        product = self._product(stock=0)
        self.assertEqual(self._save(product, active=False), [])
        self.assertEqual(self._save(product, price=Decimal("7.00")), [])
        self.assertEqual(self._save(product, stock=4), [])
        self.assertEqual(self._save(product, price=Decimal("8.00")), [])
        self.assertEqual(
            self._page(product),
            [
                (
                    "Shoppers who saved it or set a price alert can be "
                    "told of the lower price."
                ),
                (
                    "Shoppers who saved it or asked to know can be told "
                    "it is back in stock."
                ),
            ],
        )

        change = AgentChange.objects.get()
        with self._told() as said:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(said, [("price", (12.4, 9.92)), ("stock", None)])
        # Told once.
        self.assertEqual(self._save(product, active=False), [])
        self.assertEqual(self._save(product, active=True), [])

    def test_a_save_that_changes_all_at_once_tells_each_thing_once(
        self,
    ) -> None:
        product = self._product(stock=0)
        # Taken off sale with another price, which nobody saw.
        self._save(product, active=False, price=Decimal("20.00"))

        self.assertEqual(
            self._save(product, active=True, price=Decimal("8.00"), stock=1),
            [("price", (12.4, 9.92)), ("stock", None)],
        )

    def test_a_higher_price_than_they_saw_is_no_drop(self) -> None:
        product = self._product()
        self._save(product, active=False, price=Decimal("20.00"))
        self._save(product, price=Decimal("15.00"))

        self.assertEqual(self._page(product), [])
        self.assertEqual(self._save(product, active=True), [])

    def test_one_never_on_sale_or_only_hidden_tells_nobody(self) -> None:
        for fields in ({"active": False, "stock": 0}, {"stock": 3}):
            with self.subTest(fields=fields):
                product = self._product(**fields)
                self._save(product, active=False)
                self._save(product, stock=product.stock + 2)
                if not fields.get("active", True):
                    self._save(product, price=Decimal("5.00"))

                self.assertEqual(self._page(product), [])
                self.assertEqual(self._save(product, active=True), [])
