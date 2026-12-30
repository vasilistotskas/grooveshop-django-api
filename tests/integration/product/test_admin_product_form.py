"""The product's form in the admin: what comes first, what the customer pays
beside the price, and a new product added in one go (#1414)."""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib import admin as django_admin
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import override
from djmoney.money import Money
from measurement.measures import Weight
from PIL import Image

from admin.base import BaseInlineMixin
from product.admin.product import ProductAdmin
from product.admin.product_inlines import ProductImageInline
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.models.offer_spell import ProductOfferSpell
from product.models.product import Product
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories import PromotionFactory
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tests.utils.admin_forms import form_data, submit_change_page
from tests.utils.model_fields import model_field
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import switch_store_settings
from user.factories import UserAccountFactory
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db

ADD = "admin:product_product_add"
PRICE = "admin:product_product_customer_price"

UNFILLED = "Shown once the price and the VAT are filled in."
REFUSED = "Not shown: something filled in here cannot be saved as it is."

FIRST_TAB = (
    "name",
    "price",
    "customer_price",
    "vat",
    "category",
    "stock",
    "active",
    "description",
)
CODES_TAB = (
    "brand",
    "sku",
    "external_reference",
    "gtin",
    "mpn",
    "has_no_identifiers",
    "feed_title",
    "variant_group",
)


@pytest.fixture
def tenant():
    tenant = store_tenant("product_form")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture
def client():
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


@pytest.fixture
def vat():
    return VatFactory(value=Decimal("24.0"))


def png_bytes() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (40, 40), "blue").save(stream, "PNG")
    return stream.getvalue()


def tabs_of(page):
    return [
        tuple(options["fields"])
        for _title, options in page.context["adminform"].fieldsets
    ]


def client_of(tenant, role):
    client = Client()
    client.force_login(
        store_staff(tenant, role=role), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


@pytest.mark.parametrize(
    ("role", "cost"),
    [
        (TenantMembershipRole.OWNER, ("cost_price",)),
        (TenantMembershipRole.ADMIN, ()),
    ],
)
def test_the_first_tab_holds_what_a_product_is_sold_by(tenant, role, cost):
    """The cost price, for the owner alone, stays with the price."""
    product = ProductFactory(num_images=0, num_reviews=0)
    page = client_of(tenant, role).get(
        reverse("admin:product_product_change", args=[product.pk])
    )

    tabs = tabs_of(page)
    assert tabs[0] == (*FIRST_TAB[:3], *cost, *FIRST_TAB[3:])
    assert CODES_TAB in tabs[1:]


def test_photos_are_on_the_page_s_general_tab():
    """An inline that is no tab is drawn under the fields, whichever of their
    tabs is open."""
    inlines = django_admin.site._registry[Product].inlines
    assert ProductImageInline in inlines
    typed_inlines: list[type[BaseInlineMixin]] = []
    for inline in inlines:
        assert issubclass(inline, BaseInlineMixin), inline
        typed_inlines.append(inline)
    assert [inline for inline in typed_inlines if not inline.tab] == [
        ProductImageInline
    ]


def test_the_add_form_asks_only_for_what_can_be_filled_in(client):
    page = client.get(reverse(ADD))

    readonly = set(django_admin.site._registry[Product].readonly_fields)
    shown = {name for tab in tabs_of(page) for name in tab}
    assert shown & readonly == {"customer_price"}
    assert () not in tabs_of(page)
    prefixes = [
        inline.formset.prefix
        for inline in page.context["inline_admin_formsets"]
    ]
    assert "images" in prefixes
    assert not {"stock_reservations", "price_spells", "offer_spells"} & set(
        prefixes
    )
    [photos] = [
        inline.formset
        for inline in page.context["inline_admin_formsets"]
        if inline.formset.prefix == "images"
    ]
    assert [form["is_main"].value() for form in photos.forms] == [True]


def test_the_lower_prices_with_an_offer_are_shown_and_not_edited(client):
    product = ProductFactory(num_images=0, num_reviews=0)
    ProductOfferSpell.objects.create(
        product=product, price=Money("9.92", "EUR"), valid_from=timezone.now()
    )

    page = client.get(
        reverse("admin:product_product_change", args=[product.pk])
    )

    [offers] = [
        inline
        for inline in page.context["inline_admin_formsets"]
        if inline.formset.prefix == "offer_spells"
    ]
    assert [form.instance.price for form in offers.formset.forms] == [
        Money("9.92", "EUR")
    ]
    assert (
        offers.has_add_permission,
        offers.has_change_permission,
        offers.has_delete_permission,
    ) == (False, False, False)


def add_data(client):
    page = client.get(reverse(ADD))
    data = form_data(page.context["adminform"].form)
    for inline in page.context["inline_admin_formsets"]:
        data.update(form_data(inline.formset.management_form))
        for form in inline.formset.forms:
            data.update(form_data(form))
    # A switch that is off posts nothing. The page's script writes the slug
    # from the name.
    return {
        "slug": "a-new-product",
        **{name: value for name, value in data.items() if value is not False},
    }


def saved(response):
    """The response of a save; on a refusal, what refused it."""
    if response.status_code == 200:
        context = response.context
        pytest.fail(
            f"{context['adminform'].form.errors} "
            f"{[i.formset.errors for i in context['inline_admin_formsets']]}"
        )
    return response


def test_a_product_is_added_in_one_go_from_the_first_tab(client, vat):
    category = ProductCategoryFactory()

    response = client.post(
        reverse(ADD),
        {
            **add_data(client),
            "name": "Καλώδιο USB-C",
            "price_0": "24,90",
            "vat": vat.pk,
            "category": category.pk,
            "stock": "5",
            "images-0-image": SimpleUploadedFile("photo.png", png_bytes()),
        },
    )

    assert saved(response).status_code == 302
    product = Product.objects.get(translations__name="Καλώδιο USB-C")
    assert (product.price, product.stock, product.active) == (
        Money(Decimal("24.90"), "EUR"),
        5,
        True,
    )
    assert product.effective_price == Decimal("30.88")
    assert [photo.is_main for photo in product.images.all()] == [True]


def test_a_new_product_with_no_photo_gets_no_empty_one(client, vat):
    response = client.post(
        reverse(ADD),
        {
            **add_data(client),
            "name": "Χωρίς φωτογραφία",
            "price_0": "5",
            "vat": vat.pk,
        },
    )

    assert saved(response).status_code == 302
    product = Product.objects.get(translations__name="Χωρίς φωτογραφία")
    assert product.images.count() == 0


def test_a_price_nobody_typed_is_asked_for(client, vat):
    """The box is empty, not 0.00: nothing goes on sale for free unseen."""
    data = add_data(client)
    assert (data.get("price_0"), data["price_1"]) == (None, "EUR")

    response = client.post(
        reverse(ADD), {**data, "name": "Χωρίς τιμή", "vat": vat.pk}
    )

    assert response.status_code == 200
    assert list(response.context["adminform"].form.errors) == ["price"]


@pytest.mark.parametrize(
    ("typed", "status", "stored"), [("-5", 200, "9.90"), ("0", 302, "0")]
)
def test_a_price_is_never_negative(client, typed, status, stored):
    product = ProductFactory(
        price=Money(Decimal("9.90"), "EUR"),
        discount_percent=Decimal(0),
        num_images=0,
        num_reviews=0,
    )

    response = submit_change_page(
        client,
        reverse("admin:product_product_change", args=[product.pk]),
        price_0=typed,
    )

    assert response.status_code == status
    if status == 200:
        assert response.context["adminform"].form.errors == {
            "price": [str(_("Price cannot be negative."))]
        }
    product.refresh_from_db()
    assert product.price == Money(Decimal(stored), "EUR")


@pytest.mark.parametrize(
    ("typed", "status", "stored"),
    [("-5", 200, "4.00"), ("0", 302, "0"), ("", 302, None)],
)
def test_a_cost_price_is_never_negative(client, typed, status, stored):
    product = ProductFactory(num_images=0, num_reviews=0)
    product.cost_price = Money(Decimal(4), "EUR")
    product.save()

    response = submit_change_page(
        client,
        reverse("admin:product_product_change", args=[product.pk]),
        cost_price_0=typed,
    )

    assert response.status_code == status
    if status == 200:
        assert response.context["adminform"].form.errors == {
            "cost_price": [str(_("Cost price cannot be negative."))]
        }
    product.refresh_from_db()
    assert product.cost_price == (
        None if stored is None else Money(Decimal(stored), "EUR")
    )


def test_a_product_that_was_never_weighed_is_saved(client):
    """Its weight is 0: an empty box for it refused every save."""
    product = ProductFactory(num_images=0, num_reviews=0, stock=1)
    product.weight = Weight(kg=0)
    product.save()

    response = submit_change_page(
        client,
        reverse("admin:product_product_change", args=[product.pk]),
        stock=4,
    )

    assert response.status_code == 302
    product.refresh_from_db()
    assert (product.stock, product.weight) == (4, Weight(kg=0))


def figures(client, **query):
    """The words of the customer's price, for the values in the boxes."""
    with override("en"):
        response = client.get(
            reverse(PRICE), {"price_1": "EUR", "discount_percent": "0", **query}
        )
    assert response.status_code == 200
    text = response.content.decode()
    for tag in ("<span", "</span>"):
        text = text.replace(tag, f"\n{tag}")
    words = " ".join(
        part.split(">", 1)[-1] for part in text.splitlines() if part.strip()
    )
    return " ".join(words.split())


@pytest.mark.parametrize(
    ("rate", "typed", "discount", "said"),
    [
        ("24.0", "24,90", "0", "€30.88 With VAT 24%."),
        ("24.0", "24.90", "0", "€30.88 With VAT 24%."),
        (
            "24.0",
            "24,90",
            "10",
            "€27.79 With VAT 24%. The discount of 10% is taken off.",
        ),
        ("0.0", "24,90", "0", "€24.90 The VAT is zero."),
        ("24.0", "", "0", UNFILLED),
        (None, "24,90", "0", UNFILLED),
        # What the save refuses: two numbers to two people, a price below
        # zero, a discount outside 0 to 100 or on nothing.
        ("24.0", "1.234", "0", REFUSED),
        ("24.0", "-5", "0", REFUSED),
        ("24.0", "24,90", "150", REFUSED),
        ("24.0", "24,90", "-50", REFUSED),
        ("24.0", "24,90", "", REFUSED),
        ("24.0", "0", "10", REFUSED),
        ("24.0", "0", "0", "€0.00 With VAT 24%."),
        (
            "24.0",
            "24,90",
            "100",
            "€0.00 With VAT 24%. The discount of 100% is taken off.",
        ),
    ],
)
def test_the_customer_s_price_follows_the_boxes(
    client, rate, typed, discount, said
):
    vat = "" if rate is None else VatFactory(value=Decimal(rate)).pk

    assert (
        figures(client, price_0=typed, vat=vat, discount_percent=discount)
        == said
    )


def test_the_customer_s_price_has_the_promotion_of_its_category(client, vat):
    category = ProductCategoryFactory()
    promotion = PromotionFactory(
        benefit_type=BenefitType.PERCENTAGE,
        benefit_value=Decimal(50),
        target_scope=TargetScope.CATEGORIES,
        trigger=PromotionTrigger.AUTOMATIC,
    )
    promotion.categories.add(category)
    switch_store_settings(PROMOTIONS_ENABLED=True)

    typed = {"price_0": "10", "vat": vat.pk}
    assert figures(client, **typed) == "€12.40 With VAT 24%."
    assert figures(client, **typed, category=category.pk) == (
        "€6.20 With VAT 24%. A promotion that runs now is taken off."
    )


def test_a_store_with_wholesale_prices_is_told_who_pays_another(vat):
    tenant = store_tenant("product_form_b2b", b2b_enabled=True)
    previous = bind_store_tenant(tenant)
    try:
        client = client_of(tenant, TenantMembershipRole.OWNER)
        typed = {"price_0": "10", "vat": vat.pk}
        switch_store_settings(B2B_WHOLESALE_ENABLED=False)
        assert figures(client, **typed) == "€12.40 With VAT 24%."
        switch_store_settings(B2B_WHOLESALE_ENABLED=True)
        assert figures(client, **typed) == (
            "€12.40 With VAT 24%. Approved wholesale customers pay the price "
            "of their group."
        )
    finally:
        unbind_store_tenant(previous)


def test_asking_for_a_price_changes_nothing(client, vat):
    product = ProductFactory(num_images=0, num_reviews=0)
    before = Product.objects.values().get(pk=product.pk)

    said = figures(client, product=product.pk, price_0="10", vat=vat.pk)

    assert said == "€12.40 With VAT 24%."
    assert Product.objects.values().get(pk=product.pk) == before


@pytest.mark.parametrize(
    ("query", "permission"),
    [("product", "has_change_permission"), ("", "has_add_permission")],
)
def test_the_customer_s_price_is_for_those_who_may_write_one(
    client, vat, query, permission
):
    """Staff who only read products, and a page of the shop's own visitor."""
    product = ProductFactory(num_images=0, num_reviews=0)
    typed = {"price_0": "10", "price_1": "EUR", "vat": vat.pk}
    if query:
        typed[query] = product.pk

    with patch.object(ProductAdmin, permission, return_value=False):
        assert client.get(reverse(PRICE), typed).status_code == 403
    visitor = Client()
    visitor.force_login(UserAccountFactory())
    assert visitor.get(reverse(PRICE), typed).status_code == 302


def test_the_price_per_unit_follows_the_boxes_too(client, vat):
    """6.00 without VAT is 7.44, and 3.72 at half the price."""
    typed = {
        "price_0": "6",
        "vat": vat.pk,
        "net_quantity": "750",
        "net_quantity_unit": "ml",
    }

    assert figures(client, **typed).startswith("€7.44 €9.92 per litre With VAT")
    assert figures(client, **typed, discount_percent="50").startswith(
        "€3.72 €4.96 per litre With VAT"
    )
    assert "per litre" not in figures(client, price_0="6", vat=vat.pk)


@pytest.mark.parametrize("missing", ["net_quantity", "net_quantity_unit"])
def test_half_a_quantity_leaves_the_customer_s_price(client, vat, missing):
    typed = {
        "price_0": "6",
        "vat": vat.pk,
        "net_quantity": "750",
        "net_quantity_unit": "ml",
        missing: "",
    }

    assert figures(client, **typed).startswith(
        "€7.44 The price per unit shows once the quantity and its unit are "
        "both filled in. With VAT"
    )
    # What a save refuses for another reason is still refused.
    assert "cannot be saved" in figures(
        client, **{**typed, "discount_percent": "101"}
    )


def test_a_saved_quantity_of_three_decimals_is_not_unclear(client, vat):
    product = ProductFactory(
        vat=vat,
        net_quantity=Decimal("1.488"),
        net_quantity_unit="m2",
        num_images=0,
        num_reviews=0,
    )
    typed = {
        "price_0": "6",
        "vat": vat.pk,
        "net_quantity": "1.488",
        "net_quantity_unit": "m2",
    }

    assert "€5.00 per square metre" in figures(
        client, **typed, product=product.pk
    )
    assert "cannot be saved" in figures(client, **typed)


def test_the_net_quantity_is_a_tab_of_its_own_after_the_first(client):
    tabs = tabs_of(client.get(reverse(ADD)))

    assert tabs.index(("net_quantity", "net_quantity_unit")) > 0


def test_the_page_shows_the_saved_price_before_any_script_runs(client, vat):
    product = ProductFactory(
        price=Money(Decimal(10), "EUR"),
        discount_percent=Decimal(0),
        vat=vat,
        net_quantity=Decimal(500),
        net_quantity_unit="g",
        num_images=0,
        num_reviews=0,
    )
    page = client.get(
        reverse("admin:product_product_change", args=[product.pk])
    ).content.decode()

    price = page[page.index('id="customer-price"') :]
    price = price[: price.index("</div>")]
    assert "€12,40" in price
    # Written as the price above it is.
    assert "€24,80 ανά κιλό" in price


def test_the_list_shows_the_customer_s_price_over_the_one_without_vat(vat):
    product = ProductFactory(
        price=Money(Decimal(10), "EUR"),
        discount_percent=Decimal(10),
        vat=vat,
        num_images=0,
        num_reviews=0,
    )
    model_admin = django_admin.site._registry[Product]
    assert isinstance(model_admin, ProductAdmin)

    with override("en"):
        assert [str(line) for line in model_admin.pricing_info(product)] == [
            "€11.16",
            "€10.00 without VAT, -10%",
        ]
        product.effective_price = None
        assert model_admin.pricing_info(product)[0] == "—"
        assert (
            str(model_field(Product, "price").verbose_name)
            == "Price without VAT"
        )


def test_no_child_of_a_form_makes_its_card_wider():
    """A browser lets a ``<fieldset>`` be no narrower than its widest child:
    one wide editor carried every help text past the card."""
    sheet = Path(settings.SRC_DIR, "static/css/admin.css").read_text()

    [rule] = [
        block.split("}")[0] for block in sheet.split("fieldset.module {")[1:]
    ]
    assert rule.split() == ["min-width:", "0;"]
