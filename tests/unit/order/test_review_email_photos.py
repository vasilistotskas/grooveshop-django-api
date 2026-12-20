"""Product photos in review-inviting emails (review_request, delivered, completed)."""

from __future__ import annotations

import pytest
from django.test import override_settings
from django.utils import translation

from core.utils.tenant_urls import get_tenant_media_image_url
from emails.recipients import Recipient
from emails.registry import registry
from emails.render import render
from order.emails import REVIEW_FORM_FRAGMENT, _review_links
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


def _expected_img_tag(image_url: str, alt: str) -> str:
    return (
        f'<img src="{image_url}" alt="{alt}" width="64" height="64" '
        'style="display: block; width: 64px; height: 64px; '
        "object-fit: contain; border-radius: 6px; background-color: #ffffff; "
        'border: 1px solid #e5e7eb;">'
    )


@override_settings(MEDIA_STREAM_BASE_URL="https://assets.example.test")
def test_review_links_includes_image_url_for_product_with_main_image_and_none_without():
    with_photo = _named_product("alpha-lamp", "Alpha Lamp", with_image=True)
    without_photo = _named_product("beta-cable", "Beta Cable", with_image=False)
    order = _order_with([with_photo, without_photo])

    expected_image_url = get_tenant_media_image_url(with_photo.main_image_path)
    assert expected_image_url is not None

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


@override_settings(MEDIA_STREAM_BASE_URL="https://assets.example.test")
@pytest.mark.parametrize("email_key", REVIEW_EMAIL_KEYS)
def test_review_email_renders_exact_img_for_product_with_photo(email_key):
    product = _named_product("ceramic-mug", "Ceramic Mug", with_image=True)
    order = _order_with([product])
    expected_url = get_tenant_media_image_url(product.main_image_path)
    assert expected_url is not None

    rendered = render(
        registry.get(email_key),
        order,
        Recipient(address=order.email, language="en"),
    )

    assert _expected_img_tag(expected_url, "Ceramic Mug") in rendered.html


@override_settings(MEDIA_STREAM_BASE_URL="https://assets.example.test")
@pytest.mark.parametrize("email_key", REVIEW_EMAIL_KEYS)
def test_review_email_renders_no_img_when_product_has_no_photo(email_key):
    product = _named_product("plain-book", "Plain Book", with_image=False)
    order = _order_with([product])

    rendered = render(
        registry.get(email_key),
        order,
        Recipient(address=order.email, language="en"),
    )

    assert "<img" not in rendered.html
    assert "<strong>Plain Book</strong>" in rendered.html
