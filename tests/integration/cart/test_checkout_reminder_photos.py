"""The checkout reminder shows each product's photo (django#1266).

An account's cart and a guest's, a product without a photo beside one that has
one, and the preview's sample, which is made of the store's own products.
"""

from __future__ import annotations

import re

import pytest
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import translation

from cart.factories import CartFactory, CartItemFactory
from cart.models import Cart
from cart.reminder_switch import REMINDER_EMAIL
from core.utils.tenant_urls import email_product_thumbnail_url
from emails.preview import build_preview
from emails.recipients import Recipient
from emails.registry import registry
from emails.render import render
from emails.types import RenderEnv
from order.tasks.periodic import send_checkout_abandonment_emails
from product.factories import ProductFactory
from product.factories.image import ProductImageFactory
from product.models import Product
from tests.utils.checkout_reminders import (
    bought_before,
    left_checkout,
    set_reminder_hours,
    tick,
    told_of_consent,
)
from tests.utils.mail import multipart_email
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db

ASSETS_HOST = "https://assets.example.test"

_IMAGE = re.compile(r"<img [^>]*>")


@pytest.fixture(autouse=True)
def store(settings):
    settings.MEDIA_STREAM_BASE_URL = ASSETS_HOST
    previous = bind_store_tenant(
        store_tenant("photo_store", default_locale="en")
    )
    set_reminder_hours(1, 24)
    mail.outbox.clear()
    yield
    unbind_store_tenant(previous)


def named(name: str, *, photo: bool, **fields):
    """A product on sale, called *name* in English and "*name* (el)" in
    Greek."""
    product = ProductFactory(
        num_images=0,
        num_reviews=0,
        **{"active": True, "stock": 5, **fields},
    )
    for code, text in (("el", f"{name} (el)"), ("en", name)):
        product.set_current_language(code)
        product.name = text
    product.save()
    if photo:
        ProductImageFactory(product=product, is_main=True)
    return product


def photo_tag(product: Product) -> str:
    """Decorative (the name is beside it), with a fixed size, as JPEG."""
    url = email_product_thumbnail_url(
        product.main_image_path, assets_base_url=ASSETS_HOST
    )
    assert url is not None
    assert url.startswith(f"{ASSETS_HOST}/") and url.endswith(".jpeg")
    return (
        f'<img src="{url}" alt="" width="64" height="64" '
        'style="display: block; width: 64px; height: 64px; '
        "object-fit: contain; border-radius: 6px; background-color: #ffffff; "
        'border: 1px solid #e5e7eb;">'
    )


def product_cells(html: str) -> list[str]:
    """The first cell of each line of the cart, spaces between tags gone."""
    [body] = re.findall(r"<tbody>(.*?)</tbody>", html, re.DOTALL)
    return [
        re.sub(r">\s+<", "><", cell).strip()
        for cell in re.findall(
            r"<tr>\s*<td>(.*?)</td>\s*<td>\d+</td>\s*</tr>", body, re.DOTALL
        )
    ]


def account_cart():
    user = UserAccountFactory(num_addresses=0, language_code="en")
    bought_before(user)
    return CartFactory(user=user, num_cart_items=0)


def guest_cart() -> Cart:
    return Cart.objects.create()


def sent_html(cart: Cart) -> str:
    """The reminder about *cart*, as the hourly run sends it."""
    if cart.user_id is None:
        assert tick(cart).status_code == 204
    visit = left_checkout(cart)
    if cart.user_id is None:
        told_of_consent(visit)
    mail.outbox.clear()

    assert send_checkout_abandonment_emails.run() == 1

    [message] = mail.outbox
    [(html, _mimetype)] = multipart_email(message).alternatives
    assert isinstance(html, str)
    return html


@pytest.mark.parametrize("new_cart", [account_cart, guest_cart])
class TestTheMail:
    def test_a_line_shows_its_products_main_photo(self, new_cart):
        lamp = named("Lamp", photo=True)
        ProductImageFactory(product=lamp, is_main=False)
        cart = new_cart()
        CartItemFactory(cart=cart, product=lamp, quantity=1)

        html = sent_html(cart)

        assert _IMAGE.findall(html) == [photo_tag(lamp)]
        [cell] = product_cells(html)
        assert cell.index("<img") < cell.index("Lamp")

    def test_a_product_without_one_leaves_no_gap(self, new_cart):
        lamp = named("Lamp", photo=True)
        cable = named("Cable", photo=False)
        cart = new_cart()
        for product in (lamp, cable):
            CartItemFactory(cart=cart, product=product, quantity=1)

        html = sent_html(cart)

        assert _IMAGE.findall(html) == [photo_tag(lamp)]
        assert "Cable" in product_cells(html)

    def test_a_withdrawn_products_photo_is_left_out_with_it(self, new_cart):
        lamp = named("Lamp", photo=True)
        gone = named("Gone", photo=True, active=False)
        cart = new_cart()
        for product in (lamp, gone):
            CartItemFactory(cart=cart, product=product, quantity=1)

        assert _IMAGE.findall(sent_html(cart)) == [photo_tag(lamp)]


def queries_to_render(lines: int) -> int:
    cart = account_cart()
    for number in range(lines):
        CartItemFactory(
            cart=cart,
            product=named(f"Lamp {number}", photo=True),
            quantity=1,
        )
    env = RenderEnv(
        language="en",
        recipient=Recipient(address=cart.user.email, language="en"),
    )
    email_type = registry.get(REMINDER_EMAIL)
    render(email_type, cart, env)  # what a first render caches

    with CaptureQueriesContext(connection) as queries:
        html = render(email_type, cart, env).html

    assert len(_IMAGE.findall(html)) == lines
    return len(queries)


def test_the_queries_do_not_grow_with_the_lines():
    assert queries_to_render(1) == queries_to_render(5)


class TestTheSample:
    def preview(self, language: str = "en"):
        preview = build_preview(
            registry.get(REMINDER_EMAIL), order_id=None, language=language
        )
        assert preview.error is None
        return preview

    def lines(self, language: str = "en") -> list[str]:
        return re.findall(
            r"^- (.+)$", self.preview(language).text, re.MULTILINE
        )

    def test_it_is_the_stores_newest_products_those_with_a_photo_first(self):
        named("Old lamp", photo=True)
        lamp = named("Lamp", photo=True)
        chair = named("Chair", photo=True)
        named("Cable", photo=False)

        assert self.lines() == ["Chair x 1", "Lamp x 2"]
        assert _IMAGE.findall(self.preview().html) == [
            photo_tag(chair),
            photo_tag(lamp),
        ]

    def test_it_names_them_in_the_language_of_the_preview(self):
        named("Lamp", photo=False)

        assert self.lines("el") == ["Lamp (el) x 1"]
        assert self.lines("en") == ["Lamp x 1"]

    def test_its_names_do_not_depend_on_the_language_it_is_built_in(self):
        named("Lamp", photo=False)
        env = RenderEnv(
            language="el",
            recipient=Recipient(address="shopper@example.com", language="el"),
        )
        email_type = registry.get(REMINDER_EMAIL)

        with translation.override("en"):
            cart = email_type.sample(env)

        assert "- Lamp (el) x 1" in render(email_type, cart, env).text

    def test_a_product_that_is_not_on_sale_is_not_shown(self):
        named("Lamp", photo=False)
        named("Hidden", photo=True, active=False)
        named("Deleted", photo=True).delete()

        assert self.lines() == ["Lamp x 1"]

    def test_a_store_without_products_sees_made_up_ones(self):
        named("Hidden", photo=True, active=False)

        assert self.lines() == ["Wireless headphones x 1", "USB-C cable x 2"]
        assert _IMAGE.findall(self.preview().html) == []
