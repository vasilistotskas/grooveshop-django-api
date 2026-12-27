"""A change page saved after its row moved on (``admin.older_page``).

Each test opens a page, has somebody else change the row, and saves the page
as a browser posts it, with its own edits.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal

import pytest
from django.contrib.admin.models import LogEntry
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils.translation import override
from djmoney.money import Money
from extra_settings.models import Setting
from measurement.measures import Weight

from admin.older_page import (
    FILE_MOVED,
    FILES_AGAIN,
    MOVED,
    NOT_KNOWN,
    ROW_GONE,
    ROW_MOVED,
    TEXT_MOVED,
)
from blog.factories.comment import BlogCommentFactory
from blog.factories.post import BlogPostFactory
from blog.factories.tag import BlogTagFactory
from blog.models.tag import BlogTag
from country.factories import CountryFactory
from pay_way.factories import PayWayFactory
from pay_way.models import PayWay
from product.factories.category import ProductCategoryFactory
from product.factories.image import ProductImageFactory
from product.factories.product import ProductFactory
from product.models.highlight import ProductHighlight
from product.models.product import Product
from promotion.factories.promotion import PromotionFactory
from region.factories import RegionFactory
from shipping.factories import ShippingRateFactory, ShippingZoneFactory
from shipping.models import ShippingProvider
from shipping_acs.enum.cod_payment_way import AcsCodPaymentWay
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import browser_posts
from tests.utils.staff import store_tenant
from tests.utils.store_settings import switch_store_settings
from user.factories import UserAccountFactory
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _in_english():
    with override("en"):
        yield


def _signed_in() -> Client:
    client = Client(headers={"accept-language": "en"})
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


@pytest.fixture
def client():
    return _signed_in()


@pytest.fixture
def product():
    return ProductFactory(
        price=Money(Decimal("9.90"), "EUR"),
        discount_percent=Decimal(0),
        stock=3,
        num_images=0,
        num_reviews=0,
    )


def _page_of(row) -> str:
    meta = row._meta
    return reverse(
        f"admin:{meta.app_label}_{meta.model_name}_change", args=[row.pk]
    )


def _open(client: Client, row) -> dict[str, list[str]]:
    response = client.get(_page_of(row))
    assert response.status_code == 200
    return browser_posts(response)


def _save(client: Client, row, posts, **typed):
    return client.post(
        _page_of(row),
        {**posts, **{name.replace("__", "-"): v for name, v in typed.items()}},
    )


def _name(product) -> str:
    """In the language of the page's tab."""
    return product.translations.get(language_code="el").name


def _errors(response) -> dict[str, list[str]]:
    assert response.status_code == 200
    return dict(response.context["adminform"].form.errors)


# --- One field, one person ------------------------------------------------


def test_an_edit_of_the_name_keeps_a_colleagues_price(client, product):
    """The issue's own case: nothing says the price went back down."""
    colleague = _signed_in()
    mine = _open(client, product)
    theirs = _open(colleague, product)
    assert _save(colleague, product, theirs, price_0="20").status_code == 302
    spells = product.price_spells.count()

    response = _save(client, product, mine, name="Typed name")

    assert response.status_code == 302
    product.refresh_from_db()
    assert product.price == Money(20, "EUR")
    assert _name(product) == "Typed name"
    assert product.price_spells.count() == spells
    entry = LogEntry.objects.filter(object_id=str(product.pk)).latest("pk")
    assert entry.get_change_message() == "Changed Name."


def test_a_price_both_changed_is_refused_with_both_prices(client, product):
    posts = _open(client, product)
    product.price = Money(20, "EUR")
    product.save()

    response = _save(client, product, posts, price_0="12,50", name="Typed name")

    assert _errors(response) == {
        "price": [MOVED % {"typed": "12,50 EUR", "now": "20.00 EUR"}]
    }
    product.refresh_from_db()
    assert product.price == Money(20, "EUR")

    # The box holds the price of now, and the rest is as it was typed.
    again = browser_posts(response)
    assert (again["price_0"], again["name"]) == (["20.00"], ["Typed name"])
    assert _save(client, product, again).status_code == 302
    product.refresh_from_db()
    assert product.price == Money(20, "EUR")
    assert _name(product) == "Typed name"

    # Typed again, it is a decision made on that price.
    decided = _save(client, product, again, price_0="12,50")
    assert decided.status_code == 302
    product.refresh_from_db()
    assert product.price == Money(Decimal("12.50"), "EUR")


def test_the_same_price_from_both_is_no_quarrel(client, product):
    """``12`` is what the row holds as 12.00: the second of two clicks."""
    posts = _open(client, product)

    answers = [
        _save(client, product, posts, price_0="12").status_code
        for _click in range(2)
    ]

    assert answers == [302, 302]
    product.refresh_from_db()
    assert product.price == Money(12, "EUR")


def test_a_text_that_is_no_price_still_says_that_the_price_moved(
    client, product
):
    """Its own refusal alone would leave the older price's place unseen."""
    posts = _open(client, product)
    product.price = Money(20, "EUR")
    product.save()

    response = _save(client, product, posts, price_0="1.234")

    assert _errors(response) == {
        "price": [MOVED % {"typed": "1.234 EUR", "now": "20.00 EUR"}]
    }


def test_a_choice_is_named_by_its_name(client, product):
    mine, theirs = (ProductCategoryFactory(parent=None) for _ in "ab")
    posts = _open(client, product)
    product.category = theirs
    product.save()

    response = _save(client, product, posts, category=mine.pk)

    assert _errors(response) == {
        "category": [MOVED % {"typed": str(mine), "now": str(theirs)}]
    }


def test_the_history_names_no_box_that_only_looks_edited(client, product):
    """An empty size posts its unit, and a text the editor wrote anew."""
    product.set_current_language("el")
    product.description = "<h2>Menu</h2><p>Fish\u00a0&amp; chips</p>"
    product.save()
    posts = _open(client, product)

    response = _save(
        client,
        product,
        posts,
        description="<h2>Menu</h2>\r\n<p>Fish&nbsp;&amp; chips</p>",
        gtin="4006381333931",
    )

    assert response.status_code == 302
    entry = LogEntry.objects.filter(object_id=str(product.pk)).latest("pk")
    assert entry.get_change_message() == "Changed GTIN."


def test_a_space_typed_in_a_sentence_is_an_edit(client, product):
    product.set_current_language("el")
    product.description = "<p>Fish andchips</p>"
    product.save()
    posts = _open(client, product)

    response = _save(
        client, product, posts, description="<p>Fish and chips</p>"
    )

    assert response.status_code == 302
    entry = LogEntry.objects.filter(object_id=str(product.pk)).latest("pk")
    assert entry.get_change_message() == "Changed Description."


def test_a_choice_stored_as_zero_is_a_choice(client):
    """Cash is 0, beside an empty line."""
    shipment = AcsShipmentFactory(cod_payment_way=AcsCodPaymentWay.CASH)
    posts = _open(client, shipment)

    cleared = _save(client, shipment, posts, cod_payment_way="")

    assert cleared.status_code == 302
    shipment.refresh_from_db()
    assert shipment.cod_payment_way is None

    posts = _open(client, shipment)
    AcsShipment.objects.filter(pk=shipment.pk).update(
        cod_payment_way=AcsCodPaymentWay.CASH
    )
    response = _save(client, shipment, posts, cod_payment_way="1")

    assert _errors(response) == {
        "cod_payment_way": [MOVED % {"typed": "Card", "now": "Cash"}]
    }
    assert _save(client, shipment, posts).status_code == 302
    shipment.refresh_from_db()
    assert shipment.cod_payment_way == AcsCodPaymentWay.CASH


def test_a_size_typed_back_to_what_the_page_first_showed_is_an_edit(
    client, product
):
    """The weight's column has a default that is a callable, so Django keeps
    a hidden copy of what the box showed, and would compare with that."""
    product.weight = Weight(kg=1)
    product.save()
    posts = _open(client, product)
    unit = posts["weight_1"][0]
    first = posts["weight_0"][0]
    product.weight = Weight(kg=2)
    product.save()
    refused = _save(client, product, posts, weight_0="3")
    assert list(_errors(refused)) == ["weight"]
    again = browser_posts(refused)
    assert again["weight_1"] == [unit]

    response = _save(client, product, again, weight_0=first)

    assert response.status_code == 302
    product.refresh_from_db()
    assert product.weight == Weight(kg=1)
    entry = LogEntry.objects.filter(object_id=str(product.pk)).latest("pk")
    assert entry.get_change_message() == "Changed Weight."


# --- Texts ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "editor"),
    [
        ("Plain & simple.", "<p>Plain &amp; simple.</p>"),
        ("One<br>two", "<p>One<br>two</p>"),
        (
            "Start<h2>Title</h2>end",
            "<p>Start</p>\r\n<h2>Title</h2>\r\n<p>end</p>",
        ),
        (
            "<b>Bold</b> and <i>slanted</i>",
            "<p><strong>Bold</strong> and <em>slanted</em></p>",
        ),
    ],
)
def test_a_text_the_editor_put_in_a_paragraph_is_untouched(
    client, product, stored, editor
):
    """It does so as the page opens: a colleague's text stays."""
    product.set_current_language("el")
    product.description = stored
    product.save()
    posts = _open(client, product)
    product.description = "Hers"
    product.save()

    response = _save(client, product, posts, description=editor, gtin="")

    assert response.status_code == 302
    kept = product.translations.get(language_code="el")
    assert kept.description == "Hers"


def test_one_paragraph_made_of_two_is_an_edit(client, product):
    product.set_current_language("el")
    product.description = "<p>One.</p><p>Two.</p>"
    product.save()
    posts = _open(client, product)

    response = _save(client, product, posts, description="<p>One.Two.</p>")

    assert response.status_code == 302
    entry = LogEntry.objects.filter(object_id=str(product.pk)).latest("pk")
    assert entry.get_change_message() == "Changed Description."


def test_a_long_text_is_shown_whole_to_copy_from(client, product):
    typed = "My words. " * 20
    posts = _open(client, product)
    product.set_current_language("el")
    product.seo_description = "Hers"
    product.save()

    response = _save(client, product, posts, seo_description=typed)

    [refusal] = _errors(response)["seo_description"]
    assert refusal.startswith(str(TEXT_MOVED))
    assert typed.strip() in refusal
    assert browser_posts(response)["seo_description"] == ["Hers"]


def test_a_rich_text_is_shown_back_without_what_a_page_may_not_run(
    client, product
):
    posts = _open(client, product)
    product.set_current_language("el")
    product.description = "<p>Hers</p>"
    product.save()

    response = _save(
        client,
        product,
        posts,
        description='<p onclick="x()">Mine</p><script>x()</script>',
    )

    [refusal] = _errors(response)["description"]
    assert "<p>Mine</p>" in refusal
    assert "x()" not in refusal
    assert "<p>Mine</p>" in response.content.decode()
    assert browser_posts(response)["description"] == ["<p>Hers</p>"]


def test_a_plain_text_is_shown_back_escaped(client, product):
    posts = _open(client, product)
    product.set_current_language("el")
    product.seo_description = "Hers"
    product.save()

    response = _save(
        client, product, posts, seo_description="<b>x</b> " + "a" * 200
    )

    page = response.content.decode()
    assert "&lt;b&gt;x&lt;/b&gt; aaa" in page
    assert "<b>x</b>" not in page


# --- Boxes that say one thing together ----------------------------------------


@pytest.fixture
def bottle(product):
    product.net_quantity = Decimal(750)
    product.net_quantity_unit = "l"
    product.save()
    return product


def _quantity(product) -> tuple[Decimal | None, str]:
    product.refresh_from_db()
    return product.net_quantity, product.net_quantity_unit


def _colleague_sets(product, **values) -> None:
    Product.objects.filter(pk=product.pk).update(**values)


def test_a_quantity_and_its_unit_are_one_value(client, bottle):
    """750 litres is wrong. One corrects the unit, the other the quantity."""
    posts = _open(client, bottle)
    _colleague_sets(bottle, net_quantity_unit="ml")

    refused = _save(client, bottle, posts, net_quantity="0.75")

    assert _errors(refused) == {
        "net_quantity": [
            MOVED % {"typed": "0.75 Litre (L)", "now": "750 Millilitre (ml)"}
        ]
    }
    assert _quantity(bottle) == (750, "ml")
    again = browser_posts(refused)
    assert again["net_quantity"] == ["750"]
    assert again["net_quantity_unit"] == ["ml"]
    assert _save(client, bottle, again).status_code == 302
    assert _quantity(bottle) == (750, "ml")


def test_a_unit_changed_beside_a_quantity_that_moved(client, bottle):
    posts = _open(client, bottle)
    _colleague_sets(bottle, net_quantity=Decimal("0.75"))

    refused = _save(client, bottle, posts, net_quantity_unit="ml")

    assert _errors(refused) == {
        "net_quantity_unit": [
            MOVED % {"typed": "750 Millilitre (ml)", "now": "0.75 Litre (L)"}
        ]
    }
    assert _quantity(bottle) == (Decimal("0.75"), "l")


def test_both_boxes_changed_by_both_are_refused_once(client, bottle):
    posts = _open(client, bottle)
    _colleague_sets(bottle, net_quantity=Decimal(70), net_quantity_unit="ml")

    refused = _save(
        client, bottle, posts, net_quantity="0.7", net_quantity_unit="kg"
    )

    assert _errors(refused) == {
        "net_quantity": [
            MOVED % {"typed": "0.7 Kilogram (kg)", "now": "70 Millilitre (ml)"}
        ]
    }


def test_a_quantity_nobody_else_touched_is_saved_at_once(client, bottle):
    """Twice, as the second of two clicks finds its own values there."""
    posts = _open(client, bottle)
    typed = {"net_quantity": "750", "net_quantity_unit": "ml"}

    assert _save(client, bottle, posts, **typed).status_code == 302
    assert _save(client, bottle, posts, **typed).status_code == 302

    assert _quantity(bottle) == (750, "ml")


def test_a_quantity_nobody_edited_here_keeps_both_boxes(client, bottle):
    posts = _open(client, bottle)
    _colleague_sets(bottle, net_quantity_unit="ml")

    assert _save(client, bottle, posts, gtin="").status_code == 302

    assert _quantity(bottle) == (750, "ml")


def test_what_a_promotion_gives_is_one_value(client):
    """Ten percent, or ten euros."""
    promotion = PromotionFactory(
        is_active=False, benefit_type="PERCENTAGE", benefit_value=Decimal(10)
    )
    posts = _open(client, promotion)
    type(promotion).objects.filter(pk=promotion.pk).update(
        benefit_type="FIXED_AMOUNT"
    )

    refused = _save(client, promotion, posts, benefit_value="50")

    assert _errors(refused) == {
        "benefit_value": [
            MOVED
            % {
                "typed": "Percentage off 50",
                "now": "Fixed amount off 10.00",
            }
        ]
    }


# --- Several choices, and rows ----------------------------------------------


def test_the_products_of_a_promotion(client, product):
    """Kept when nobody here touched them, else named on both sides."""
    first, second = (ProductFactory(num_images=0, num_reviews=0) for _ in "ab")
    promotion = PromotionFactory(is_active=False)
    promotion.products.set([product])
    posts = _open(client, promotion)
    promotion.products.set([product, first])

    kept = _save(client, promotion, posts, name="Typed name")

    assert kept.status_code == 302
    assert set(promotion.products.all()) == {product, first}

    refused = _save(client, promotion, posts, products=[second.pk])

    assert list(_errors(refused)) == ["products"]
    assert set(promotion.products.all()) == {product, first}
    assert set(browser_posts(refused)["products"]) == {
        str(product.pk),
        str(first.pk),
    }


@pytest.fixture
def rate():
    zone = ShippingZoneFactory(
        name="Greece", country=CountryFactory(num_regions=0)
    )
    return ShippingRateFactory(
        zone=zone,
        provider=ShippingProvider.objects.get(code="flat_rate"),
        price=Money(3, "EUR"),
    )


def test_a_shipping_price_in_a_row_of_the_page(client, rate):
    zone = rate.zone
    posts = _open(client, zone)
    rate.price = Money(5, "EUR")
    rate.save()

    kept = _save(client, zone, posts, name="Typed name")

    assert kept.status_code == 302
    rate.refresh_from_db()
    assert rate.price == Money(5, "EUR")

    refused = _save(client, zone, posts, rates__0__price_0="4")

    assert refused.status_code == 200
    [rows] = refused.context["inline_admin_formsets"]
    assert rows.formset.errors == [
        {"price": [MOVED % {"typed": "4 EUR", "now": "5.00 EUR"}]}
    ]
    rate.refresh_from_db()
    assert rate.price == Money(5, "EUR")


def test_the_rows_are_judged_beside_the_regions_of_now(client, rate):
    """``ShippingRateInlineFormSet`` reads the main form's boxes: the zone was
    narrowed to a region meanwhile, where no pickup point may be."""
    rate.provider = ShippingProvider.objects.get(code="boxnow")
    rate.kind = "pickup_point"
    rate.save()
    zone = rate.zone
    posts = _open(client, zone)
    zone.set_regions([RegionFactory(country=zone.country)])

    response = _save(client, zone, posts, rates__0__price_0="4")

    assert response.status_code == 200
    [rows] = response.context["inline_admin_formsets"]
    assert len(rows.formset.non_form_errors()) == 1
    assert zone.regions.count() == 1


def _with_highlights(product) -> list[ProductHighlight]:
    with override("el"):
        rows = [
            ProductHighlight.objects.create(product=product, text=text)
            for text in ("One", "Two", "Three")
        ]
    return sorted(rows, key=lambda row: row.pk)


def _texts(product) -> list[str]:
    with override("el"):
        return sorted(str(row.text) for row in product.highlights.all())


def test_a_row_a_colleague_deleted_does_not_hold_the_page_up(client, product):
    first, *_others = _with_highlights(product)
    posts = _open(client, product)
    first.delete()

    response = _save(client, product, posts, name="Typed name")

    assert response.status_code == 302
    assert _texts(product) == ["Three", "Two"]
    product.refresh_from_db()
    assert _name(product) == "Typed name"


def test_an_edit_of_a_row_a_colleague_deleted_is_refused_once(client, product):
    first, *_others = _with_highlights(product)
    posts = _open(client, product)
    at = _row_of(posts, "highlights", first.pk)
    first.delete()

    refused = client.post(
        _page_of(product), {**posts, f"{at}-text": "Typed text"}
    )

    assert refused.status_code == 200
    [rows] = [
        inline.formset
        for inline in refused.context["inline_admin_formsets"]
        if inline.formset.prefix == "highlights"
    ]
    assert [list(form.non_field_errors()) for form in rows.initial_forms] == [
        [str(ROW_GONE)] if form.prefix == at else []
        for form in rows.initial_forms
    ]
    # Every row is still on the page, the typed one among them.
    again = browser_posts(refused)
    assert again[f"{at}-text"] == ["Typed text"]
    assert {again[f"highlights-{index}-text"][0] for index in range(3)} == {
        "Typed text",
        "Two",
        "Three",
    }

    assert client.post(_page_of(product), again).status_code == 302
    assert _texts(product) == ["Three", "Two"]


def _row_of(posts, prefix: str, pk: int) -> str:
    [at] = [
        name.removesuffix("-id")
        for name, values in posts.items()
        if name.startswith(f"{prefix}-")
        and name.endswith("-id")
        and values == [str(pk)]
    ]
    return at


def test_deleting_a_row_a_colleague_rewrote_is_asked_about_once(
    client, product
):
    first, second, _third = _with_highlights(product)
    posts = _open(client, product)
    one, two = (_row_of(posts, "highlights", row.pk) for row in (first, second))
    with override("el"):
        first.text = "Hers"
        first.save()

    marked = {**posts, f"{one}-DELETE": "on", f"{two}-DELETE": "on"}
    refused = client.post(_page_of(product), marked)

    assert refused.status_code == 200
    assert _texts(product) == ["Hers", "Three", "Two"]
    [rows] = [
        inline.formset
        for inline in refused.context["inline_admin_formsets"]
        if inline.formset.prefix == "highlights"
    ]
    [row] = [form for form in rows.initial_forms if form.prefix == one]
    assert row.non_field_errors() == [
        ROW_MOVED % {"what": str(row["text"].label)}
    ]
    again = browser_posts(refused)
    assert again[f"{one}-text"] == ["Hers"]
    # The row nobody rewrote is still marked, this one is not.
    assert f"{two}-DELETE" in again
    assert f"{one}-DELETE" not in again

    again[f"{one}-DELETE"] = ["on"]
    assert client.post(_page_of(product), again).status_code == 302
    assert _texts(product) == ["Three"]


def test_a_photo_for_a_row_a_colleague_deleted_is_not_lost_unsaid(
    client, product
):
    image = ProductImageFactory(product=product, is_main=False)
    posts = _open(client, product)
    at = _row_of(posts, "images", image.pk)
    image.delete()

    refused = client.post(
        _page_of(product),
        {**posts, f"{at}-image": SimpleUploadedFile("new.png", b"a photo")},
    )

    assert refused.status_code == 200
    [rows] = [
        inline.formset
        for inline in refused.context["inline_admin_formsets"]
        if inline.formset.prefix == "images"
    ]
    assert rows.initial_forms[0].non_field_errors() == [
        str(ROW_GONE),
        str(FILES_AGAIN),
    ]


# --- Files -------------------------------------------------------------------


def test_removing_a_picture_a_colleague_replaced_is_asked_about_once(client):
    pay_way = PayWayFactory()
    PayWay.objects.filter(pk=pay_way.pk).update(icon="uploads/old.png")
    posts = _open(client, pay_way)
    PayWay.objects.filter(pk=pay_way.pk).update(icon="uploads/hers.png")

    refused = _save(client, pay_way, posts, **{"icon-clear": "on"})

    assert _errors(refused) == {"icon": [str(FILE_MOVED)]}
    pay_way.refresh_from_db()
    assert pay_way.icon.name == "uploads/hers.png"
    again = browser_posts(refused)
    assert "icon-clear" not in again
    # The page shows the picture there is, not a box without one.
    assert "uploads/hers.png" in refused.content.decode()

    # Untouched it stays; ticked again, it is the new one that goes.
    assert _save(client, pay_way, again).status_code == 302
    pay_way.refresh_from_db()
    assert pay_way.icon.name == "uploads/hers.png"
    cleared = _save(client, pay_way, again, **{"icon-clear": "on"})
    assert cleared.status_code == 302
    pay_way.refresh_from_db()
    assert not pay_way.icon


def test_a_picture_nobody_replaced_is_removed_at_once(client):
    pay_way = PayWayFactory()
    PayWay.objects.filter(pk=pay_way.pk).update(icon="uploads/old.png")
    posts = _open(client, pay_way)

    response = _save(client, pay_way, posts, **{"icon-clear": "on"})

    assert response.status_code == 302
    pay_way.refresh_from_db()
    assert not pay_way.icon


# --- What the page says ------------------------------------------------------


def test_a_field_that_came_with_a_release_keeps_its_value(client, product):
    """The page was opened before the box was there, so it posts none."""
    posts = _open(client, product)
    shown = posts["_shown"][0].replace('"low_stock_threshold"', '"not_there"')
    assert shown != posts["_shown"][0]
    del posts["low_stock_threshold"]
    kept = product.low_stock_threshold

    response = _save(client, product, posts, _shown=shown)

    assert response.status_code == 302
    product.refresh_from_db()
    assert product.low_stock_threshold == kept


def test_a_page_that_does_not_say_what_it_showed(client, product):
    """Opened before this was released: what differs is asked about."""
    posts = _open(client, product)
    del posts["_shown"]

    assert _save(client, product, posts).status_code == 302
    response = _save(client, product, posts, price_0="12", gtin="4006381333931")

    assert _errors(response) == {
        "price": [NOT_KNOWN % {"typed": "12 EUR", "now": "9.90 EUR"}],
        "gtin": [NOT_KNOWN % {"typed": "4006381333931", "now": "empty"}],
    }


def test_a_price_nobody_had_filled_in_is_empty_not_a_currency(client, product):
    posts = _open(client, product)
    Product.objects.filter(pk=product.pk).update(cost_price=4)

    response = _save(client, product, posts, cost_price_0="5")

    assert _errors(response) == {
        "cost_price": [MOVED % {"typed": "5 EUR", "now": "4.00 EUR"}]
    }
    kept = _save(client, product, posts, name="Typed name")
    assert kept.status_code == 302
    product.refresh_from_db()
    assert product.cost_price == Money(4, "EUR")
    Product.objects.filter(pk=product.pk).update(cost_price=None)
    posts = {**posts, **browser_posts(response)}
    assert _errors(_save(client, product, posts, cost_price_0="5")) == {
        "cost_price": [MOVED % {"typed": "5 EUR", "now": "empty"}]
    }


@pytest.mark.parametrize("prefix", ["", "highlights-0-"])
def test_a_new_row_is_checked_whatever_the_page_says(client, prefix):
    """``_shown`` is posted for a row there is: beside a new product, or a
    new row of one, it takes no rule away."""
    url = reverse("admin:product_product_add")
    posts = browser_posts(client.get(url))
    if prefix:
        posts |= {
            "name": ["Typed name"],
            "slug": ["typed-name"],
            "price_0": ["5"],
            "vat": [str(VatFactory().pk)],
            "highlights-TOTAL_FORMS": ["1"],
            "highlights-0-text": ["a" * 5000],
        }

    response = client.post(url, {**posts, f"{prefix}_shown": "{}"})

    if prefix:
        assert response.status_code == 302, response.context["errors"]
        assert Product.objects.get().highlights.count() == 0
    else:
        assert set(_errors(response)) == {"price", "vat", "slug"}
        assert not Product.objects.exists()


def test_the_page_says_nothing_of_a_saved_key(client):
    """Its box is empty whether one is saved or not, and so is what the page
    says of it."""
    tenant = store_tenant("older_page_key")
    without = json.loads(_open(client, tenant)["_shown"][0])
    tenant.ai_api_key = "sk-a-saved-key"
    tenant.save()

    page = client.get(_page_of(tenant))
    with_one = json.loads(browser_posts(page)["_shown"][0])

    assert with_one["ai_api_key"] == without["ai_api_key"]
    assert "sk-a-saved-key" not in page.content.decode()


def test_the_boxes_of_a_price_name_what_refused_it(client, product):
    """As one box does, for who hears the page instead of seeing it."""
    page = client.post(
        _page_of(product), {**_open(client, product), "price_0": "x"}
    ).content.decode()

    for box in ("price_0", "price_1"):
        [tag] = re.findall(rf'<(?:input|select)[^>]*name="{box}"[^>]*>', page)
        assert 'aria-invalid="true"' in tag
        assert "id_price_error" in tag
    assert 'id="id_price_error"' in page


# --- Other kinds of page -----------------------------------------------------


def test_a_setting_two_people_change(client):
    setting = Setting.objects.get(name="RETURN_WINDOW_DAYS")
    box = setting.value_field_name
    posts = _open(client, setting)
    Setting.objects.filter(pk=setting.pk).update(**{box: 30})

    response = _save(client, setting, posts, **{box: 20})

    assert _errors(response) == {box: [MOVED % {"typed": "20", "now": "30"}]}


def test_a_json_box_written_anew_is_untouched(client):
    """The form that edits a value by its schema writes its keys in an order
    and with spaces of its own."""
    provider = ShippingProvider.objects.get(code="flat_rate")
    provider.metadata = {"a": 1, "b": [2]}
    provider.save()
    posts = _open(client, provider)
    ShippingProvider.objects.filter(pk=provider.pk).update(metadata={"hers": 1})

    response = _save(client, provider, posts, metadata='{"b":[2],\r\n"a":1}')

    assert response.status_code == 302
    provider.refresh_from_db()
    assert provider.metadata == {"hers": 1}


def test_a_lists_untouched_cell_leaves_a_colleagues_change(client):
    """Every list with cells to edit, by one of them."""
    theirs, mine = (BlogTagFactory(active=True) for _ in "ab")
    url = reverse("admin:blog_blogtag_changelist")
    formset = client.get(url).context["cl"].formset
    posts = {
        f"{formset.prefix}-{name}": value
        for name, value in formset.management_form.initial.items()
        if value is not None
    }
    for form in formset.forms:
        posts[form.add_prefix("id")] = form.instance.pk
        if form.instance.active:
            posts[form.add_initial_prefix("active")] = "True"
            if form.instance.pk != mine.pk:
                posts[form.add_prefix("active")] = "on"
    BlogTag.objects.filter(pk=theirs.pk).update(active=False)

    response = client.post(url, {**posts, "_save": "Save"})

    assert response.status_code == 302
    assert dict(
        BlogTag.objects.filter(pk__in=[mine.pk, theirs.pk]).values_list(
            "pk", "active"
        )
    ) == {mine.pk: False, theirs.pk: False}


def test_a_comment_edited_while_its_section_disappeared(client):
    switch_store_settings(
        BLOG_ENABLED=True,
        BLOG_COMMENTS_ENABLED=True,
        CUSTOMER_ACCOUNTS_ENABLED=True,
    )
    post = BlogPostFactory()
    comment = BlogCommentFactory(post=post, approved=False)
    page = _open(client, post)
    at = _row_of(page, "comments", comment.pk)
    comment.delete()
    switch_store_settings(BLOG_COMMENTS_ENABLED=False)
    refused = _save(client, post, page, **{f"{at}-approved": "on"})
    assert refused.status_code == 200
    form = refused.context["adminform"].form
    assert [e.params["typed"] for e in form.non_field_errors().as_data()] == [
        "Yes"
    ]
    assert "comments-TOTAL_FORMS" not in browser_posts(refused)
    assert _save(client, post, browser_posts(refused)).status_code == 302
