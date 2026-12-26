"""Product photos in review-inviting emails (review_request, delivered, completed)."""

from __future__ import annotations

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import translation

from core.utils.tenant_urls import email_product_thumbnail_url
from emails.preview import build_preview
from emails.recipients import Recipient
from emails.registry import registry
from emails.render import render
from emails.types import RenderEnv
from order.emails.context import REVIEW_FORM_FRAGMENT
from order.emails.customer import _review_links
from order.enum.status import OrderStatus
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from product.factories.image import ProductImageFactory
from product.factories.product import ProductFactory
from tenant.models import TenantDomain
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

ASSETS_HOST = "https://assets.example.test"

REVIEW_EMAIL_KEYS = (
    "order.review_request",
    "order.delivered",
    "order.completed",
)


@pytest.fixture(autouse=True)
def store():
    tenant = store_tenant("photo_store", default_locale="en")
    TenantDomain.objects.get_or_create(
        domain="photo-store.example",
        defaults={"tenant": tenant, "is_primary": True},
    )
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


def _named_product(slug: str, name: str, *, with_image: bool):
    product = ProductFactory(num_images=0, num_reviews=0, slug=slug)
    product.set_current_language("en")
    product.name = name
    product.save()
    if with_image:
        ProductImageFactory(product=product, is_main=True)
    return product


def _order_with(products):
    user = UserAccountFactory(num_addresses=0, language_code="en")
    order = OrderFactory(
        status=OrderStatus.DELIVERED,
        user=user,
        email=user.email,
        language_code="en",
        num_order_items=0,
    )
    for product in products:
        OrderItemFactory(order=order, product=product, quantity=1)
    return order


def _thumbnail(image_path: str) -> str:
    url = email_product_thumbnail_url(image_path, assets_base_url=ASSETS_HOST)
    assert url is not None
    return url


def _expected_img_tag(image_url: str) -> str:
    # Decorative: the product's name is printed beside it.
    return (
        f'<img src="{image_url}" alt="" width="64" height="64" '
        'style="display: block; width: 64px; height: 64px; '
        "object-fit: contain; border-radius: 6px; background-color: #ffffff; "
        'border: 1px solid #e5e7eb;">'
    )


@override_settings(MEDIA_STREAM_BASE_URL=ASSETS_HOST)
def test_review_links_includes_image_url_for_product_with_main_image_and_none_without():
    with_photo = _named_product("alpha-lamp", "Alpha Lamp", with_image=True)
    without_photo = _named_product("beta-cable", "Beta Cable", with_image=False)
    order = _order_with([with_photo, without_photo])

    expected_image_url = _thumbnail(with_photo.main_image_path)

    with translation.override("en"):
        links = _review_links(order, "en")

    assert links == [
        {
            "name": "Alpha Lamp",
            "url": (
                f"https://photo-store.example/en/products/{with_photo.id}/"
                f"alpha-lamp{REVIEW_FORM_FRAGMENT}"
            ),
            "image_url": expected_image_url,
        },
        {
            "name": "Beta Cable",
            "url": (
                f"https://photo-store.example/en/products/{without_photo.id}/"
                f"beta-cable{REVIEW_FORM_FRAGMENT}"
            ),
            "image_url": None,
        },
    ]


@override_settings(MEDIA_STREAM_BASE_URL=ASSETS_HOST)
@pytest.mark.parametrize("email_key", REVIEW_EMAIL_KEYS)
def test_review_email_renders_exact_img_for_product_with_photo(email_key):
    product = _named_product("ceramic-mug", "Ceramic Mug", with_image=True)
    order = _order_with([product])
    expected_url = _thumbnail(product.main_image_path)

    rendered = render(
        registry.get(email_key),
        order,
        RenderEnv(
            language="en",
            recipient=Recipient(address=order.email, language="en"),
        ),
    )

    assert _expected_img_tag(expected_url) in rendered.html


@override_settings(MEDIA_STREAM_BASE_URL=ASSETS_HOST)
@pytest.mark.parametrize("email_key", REVIEW_EMAIL_KEYS)
def test_review_email_renders_no_img_when_product_has_no_photo(email_key):
    product = _named_product("plain-book", "Plain Book", with_image=False)
    order = _order_with([product])

    rendered = render(
        registry.get(email_key),
        order,
        RenderEnv(
            language="en",
            recipient=Recipient(address=order.email, language="en"),
        ),
    )

    assert "<img" not in rendered.html
    assert "<strong>Plain Book</strong>" in rendered.html


@override_settings(MEDIA_STREAM_BASE_URL=ASSETS_HOST)
def test_the_photo_is_the_main_image_not_a_secondary_one():
    product = _named_product("ceramic-mug", "Ceramic Mug", with_image=False)
    for _ in range(2):
        ProductImageFactory(product=product, is_main=False)
    main = ProductImageFactory(product=product, is_main=True)
    for _ in range(2):
        ProductImageFactory(product=product, is_main=False)
    order = _order_with([product])

    with translation.override("en"):
        links = _review_links(order, "en")

    assert [link["image_url"] for link in links] == [
        _thumbnail(main.main_image_path)
    ]


@override_settings(MEDIA_STREAM_BASE_URL=ASSETS_HOST)
def test_a_product_with_only_secondary_images_shows_no_photo():
    product = _named_product("ceramic-mug", "Ceramic Mug", with_image=False)
    for _ in range(2):
        ProductImageFactory(product=product, is_main=False)
    order = _order_with([product])

    with translation.override("en"):
        links = _review_links(order, "en")

    assert [link["image_url"] for link in links] == [None]


@override_settings(MEDIA_STREAM_BASE_URL=ASSETS_HOST)
def test_a_sample_preview_shows_no_photo_of_a_real_product_with_its_id():
    # The sample order's lines are unsaved Product(id=1) and Product(id=2).
    real = ProductFactory(id=1, num_images=0, num_reviews=0)
    ProductImageFactory(product=real, is_main=True)

    preview = build_preview(
        registry.get("order.review_request"), order_id=None, language="en"
    )

    assert preview.error is None
    assert "<strong>Wireless headphones</strong>" in preview.html
    assert "<strong>USB-C cable</strong>" in preview.html
    assert "<img" not in preview.html


def _assets_host_lookups(products) -> int:
    """How many times ``_review_links`` asked for the store's assets host."""
    order = _order_with(products)
    with (
        translation.override("en"),
        CaptureQueriesContext(connection) as queries,
    ):
        _review_links(order, "en")
    return sum(
        "tenant_tenantdomain" in query["sql"]
        and "assets" in query["sql"].lower()
        for query in queries.captured_queries
    )


@override_settings(MEDIA_STREAM_BASE_URL=ASSETS_HOST)
def test_the_assets_host_is_looked_up_once_however_many_products_have_photos():
    one = _assets_host_lookups(
        [_named_product("lamp-0", "Lamp 0", with_image=True)]
    )
    five = _assets_host_lookups(
        [
            _named_product(f"lamp-{n}", f"Lamp {n}", with_image=True)
            for n in range(1, 6)
        ]
    )

    assert one == 1
    assert five == 1
