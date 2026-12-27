"""Two deletions of sortable rows in the same instant, on two connections.

Each closes the gap it leaves among its siblings, and a category the one in
its tree too, so each writes rows that the other deletes. Whichever comes
first, neither fails, the row goes once, and the order and the tree are whole.

And one beside whoever else holds the same products: a cart or a checkout,
the import, another product's page.
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from typing import Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIClient

from blog.factories.category import BlogCategoryFactory
from core.models import lock_ordering_before
from order.inventory.stock import StockManager
from product.catalogue import changes
from product.enum.category import CategoryImageTypeEnum
from product.factories.attribute import AttributeFactory
from product.factories.attribute_value import AttributeValueFactory
from product.factories.category import ProductCategoryFactory
from product.factories.category_image import ProductCategoryImageFactory
from product.factories.image import ProductImageFactory
from product.factories.product import ProductFactory
from product.models.image import ProductImage
from product.models.product import Product
from product.models.relation import ProductRelation
from tag.factories.tag import TagFactory
from tag.models.tag import Tag
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import browser_posts
from tests.utils.concurrency import in_thread, race_each
from tests.utils.ordering import assert_no_gap, assert_tree_is_whole
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db(transaction=True)

#: The threads meet at another point of the deletions each time.
ROUNDS = 3

#: As long as one writer may wait for another, or take.
SECONDS = 15


def delete_at_once(*rows: Any) -> list[bool]:
    """Delete *rows*, each as its own page read it; whether each deletion
    found its row."""
    loaded = [type(row)._base_manager.get(pk=row.pk) for row in rows]
    answers, failures = race_each(*[row.delete for row in loaded])
    assert failures == []
    return sorted(bool(deleted) for deleted, _each in answers)


CATEGORIES = pytest.mark.parametrize(
    "factory", [ProductCategoryFactory, BlogCategoryFactory]
)


def branch(factory: Any) -> dict[str, Any]:
    """Three categories, the second with three children, the second of them
    with three of its own."""
    _first, top, _last = (factory() for _ in range(3))
    older, child, younger = (factory(parent=top) for _ in range(3))
    _one, grandchild, _three = (factory(parent=child) for _ in range(3))
    return {
        "top": top,
        "older": older,
        "child": child,
        "younger": younger,
        "grandchild": grandchild,
    }


@CATEGORIES
@pytest.mark.parametrize(
    "names",
    [
        ("child", "top"),
        ("grandchild", "top"),
        ("child", "older"),
        ("child", "younger"),
        ("grandchild", "younger"),
        ("child", "child"),
    ],
    ids="-and-".join,
)
def test_two_categories(factory, names):
    model = factory._meta.model
    for _ in range(ROUNDS):
        made = branch(factory)
        rows = [made[name] for name in names]

        found = delete_at_once(*rows)

        # A category that went with its parent is already gone, unless its
        # own deletion came first.
        if names == ("child", "child"):
            assert found == [False, True]
        assert found[-1]
        assert not model.objects.filter(pk__in=[r.pk for r in rows]).exists()
        assert_no_gap(model, "parent_id")
        assert_tree_is_whole(model)


def test_two_tags():
    for _ in range(ROUNDS):
        tags = [TagFactory() for _ in range(4)]

        assert delete_at_once(tags[1], tags[2]) == [True, True]

        assert not Tag.objects.filter(pk__in=[tags[1].pk, tags[2].pk]).exists()
        assert_no_gap(Tag)


def test_one_tag_twice():
    for _ in range(ROUNDS):
        tags = [TagFactory() for _ in range(4)]

        assert delete_at_once(tags[1], tags[1]) == [False, True]

        assert not Tag.objects.filter(pk=tags[1].pk).exists()
        assert_no_gap(Tag)


def _photos() -> tuple[list[Any], Callable[[], Any]]:
    product = ProductFactory(num_images=0, num_reviews=0)
    return [ProductImageFactory(product=product) for _ in range(4)], (
        # A product's own ``delete()`` only marks it.
        Product.objects.filter(pk=product.pk).hard_delete
    )


def _values() -> tuple[list[Any], Callable[[], Any]]:
    # Among others, so its deletion writes their rows.
    attribute = [AttributeFactory() for _ in range(3)][1]
    return [
        AttributeValueFactory(attribute=attribute) for _ in range(4)
    ], attribute.delete


def _category_photos() -> tuple[list[Any], Callable[[], Any]]:
    category = [ProductCategoryFactory() for _ in range(3)][1]
    return [
        ProductCategoryImageFactory(category=category, image_type=kind)
        for kind in CategoryImageTypeEnum
    ], category.delete


OF_A_PARENT = pytest.mark.parametrize(
    ("build", "scope"),
    [
        (_photos, ["product_id"]),
        (_values, ["attribute_id"]),
        (_category_photos, ["category_id", "image_type"]),
    ],
)


@OF_A_PARENT
@pytest.mark.parametrize("second", [1, 2], ids=["itself", "a-sibling"])
def test_two_rows_of_one_parent(build, scope, second):
    for _ in range(ROUNDS):
        rows, _delete_parent = build()

        found = delete_at_once(rows[1], rows[second])

        assert found == [second != 1, True]
        assert_no_gap(type(rows[0]), *scope)


@OF_A_PARENT
@pytest.mark.parametrize("which", [0, 2])
def test_a_row_and_its_parent(build, scope, which):
    for _ in range(ROUNDS):
        rows, delete_parent = build()
        model = type(rows[0])

        _answers, failures = race_each(rows[which].delete, delete_parent)

        assert failures == []
        assert not model.objects.filter(pk__in=[r.pk for r in rows]).exists()
        assert_no_gap(model, *scope)


def related(product: Any, *others: Any) -> None:
    for other in others:
        ProductRelation.objects.create(from_product=product, to_product=other)


def plain_product() -> Any:
    return ProductFactory(num_images=0, num_reviews=0)


class ProductPage:
    """The change page of *product*, open in a browser of its own."""

    def __init__(self, product: Any) -> None:
        self._client = Client()
        self._client.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )
        self._url = reverse("admin:product_product_change", args=[product.pk])
        self._posts: dict[str, Any] = dict(
            browser_posts(self._client.get(self._url))
        )

    def takes_off_its_related_products(self) -> None:
        rows = int(self._posts["relations-INITIAL_FORMS"][0])
        assert rows
        for i in range(rows):
            self._posts[f"relations-{i}-DELETE"] = "on"

    def adds_a_photo(self) -> None:
        assert self._posts["images-TOTAL_FORMS"] == ["0"]
        self._posts["images-TOTAL_FORMS"] = "1"
        self._posts["images-0-image"] = photo_file()

    def save(self) -> None:
        response = self._client.post(self._url, self._posts)
        assert response.status_code == 302, response.context["errors"]


def photo_file() -> SimpleUploadedFile:
    content = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(content, "PNG")
    return SimpleUploadedFile("photo.png", content.getvalue(), "image/png")


@pytest.mark.parametrize("photo", [False, True], ids=["", "and-adds-a-photo"])
@pytest.mark.parametrize("held", [0, 1], ids=["lower-key", "higher-key"])
def test_a_page_takes_off_a_product_that_a_cart_holds(photo, held):
    """A checkout, a cancel and the price run hold several products, taken by
    key. A page that held its own and asked for a second one could wait for
    them while they wait for it."""
    products = sorted((plain_product() for _ in range(2)), key=lambda p: p.pk)
    other, mine = products[held], products[1 - held]
    related(mine, other)
    page = ProductPage(mine)
    page.takes_off_its_related_products()
    if photo:
        page.adds_a_photo()
    failures: list[BaseException] = []

    with transaction.atomic():
        StockManager.lock_products([other.pk])
        in_thread(page.save, failures).finish(SECONDS)
        # The page is done and holds nothing the cart may want.
        StockManager.lock_products([mine.pk, other.pk])

    assert failures == []
    assert not ProductRelation.objects.filter(from_product=mine).exists()
    assert ProductImage.objects.filter(product=mine).count() == photo


@pytest.mark.parametrize("photos", [False, True], ids=["", "and-adds-a-photo"])
def test_two_pages_that_take_off_each_other(photos):
    first, second = plain_product(), plain_product()
    related(first, second)
    related(second, first)
    pages = [ProductPage(first), ProductPage(second)]
    for page in pages:
        page.takes_off_its_related_products()
        if photos:
            page.adds_a_photo()

    _answers, failures = race_each(*[page.save for page in pages])

    assert failures == []
    assert not ProductRelation.objects.filter(
        from_product__in=[first, second]
    ).exists()


def _a_deletion_of_a_photo(photo: ProductImage) -> None:
    lock_ordering_before(ProductImage.objects.filter(pk=photo.pk))


def _the_import(photo: ProductImage) -> None:
    changes.locked(photo.product_id)


@pytest.mark.parametrize("first_lock", [_a_deletion_of_a_photo, _the_import])
@pytest.mark.parametrize("is_main", [False, True], ids=["", "the-main-one"])
def test_a_new_photo_beside_the_deletion_of_another(first_lock, is_main):
    product = plain_product()
    # The main one comes after the one that goes, so both want to write it.
    photos = [
        ProductImageFactory(product=product, is_main=i == 2) for i in range(3)
    ]
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))
    failures: list[BaseException] = []

    def add() -> None:
        response = client.post(
            reverse("product-image-list"),
            {
                "product": product.pk,
                "image": photo_file(),
                "is_main": is_main,
                "translations": json.dumps({"en": {"altText": "New"}}),
            },
            format="multipart",
        )
        assert response.status_code == 201, response.content

    with transaction.atomic():
        first_lock(photos[1])
        adding = in_thread(add, failures)
        assert adding.blocked_within(SECONDS), failures
        # It holds neither the ordering nor a photo while it waits.
        photos[1].delete()
    adding.finish(SECONDS)

    assert failures == []
    left = ProductImage.objects.filter(product=product)
    assert left.count() == 3
    main = left.get(is_main=True)
    assert (main.pk == photos[2].pk) is not is_main
    assert_no_gap(ProductImage, "product_id")


def test_photos_of_two_products_beside_a_cart_that_holds_both():
    for _ in range(ROUNDS):
        products = [plain_product() for _ in range(2)]
        photos = [
            [ProductImageFactory(product=each) for _ in range(3)]
            for each in products
        ]

        @transaction.atomic
        def cart(pks=tuple(each.pk for each in products)) -> None:
            StockManager.lock_products(pks)

        _answers, failures = race_each(
            photos[0][0].delete, photos[1][1].delete, cart
        )

        assert failures == []
        assert_no_gap(ProductImage, "product_id")
