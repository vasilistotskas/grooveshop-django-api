"""A change page saved after its row moved on (``admin.older_page``).

Each test opens a page, has somebody else change the row, and saves the page
as a browser posts it, with its own edits.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.contrib.admin.models import LogEntry
from django.test import Client
from django.urls import reverse
from django.utils.translation import override
from djmoney.money import Money
from extra_settings.models import Setting

from admin.older_page import MOVED, NOT_KNOWN, ROW_GONE, TEXT_MOVED
from blog.factories.tag import BlogTagFactory
from blog.models.tag import BlogTag
from country.factories import CountryFactory
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.models.highlight import ProductHighlight
from product.models.product import Product
from promotion.factories.promotion import PromotionFactory
from region.factories import RegionFactory
from shipping.factories import ShippingRateFactory, ShippingZoneFactory
from shipping.models import ShippingProvider
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import browser_posts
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


# --- Texts ----------------------------------------------------------------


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
    [at] = [
        name.removesuffix("-id")
        for name, values in posts.items()
        if name.startswith("highlights-")
        and name.endswith("-id")
        and values == [str(first.pk)]
    ]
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


# --- Other kinds of page -----------------------------------------------------


def test_a_setting_two_people_change(client):
    setting = Setting.objects.get(name="RETURN_WINDOW_DAYS")
    box = setting.value_field_name
    posts = _open(client, setting)
    Setting.objects.filter(pk=setting.pk).update(**{box: 30})

    response = _save(client, setting, posts, **{box: 20})

    assert _errors(response) == {box: [MOVED % {"typed": "20", "now": "30"}]}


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
