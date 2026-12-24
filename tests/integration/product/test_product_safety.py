"""Who makes a product and its warnings, on the product page's payload and in
the admin (Regulation (EU) 2023/988 art. 19)."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.db.models import ProtectedError
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation
from extra_settings.models import Setting
from rest_framework import status
from rest_framework.test import APIClient

from country.factories import CountryFactory
from product.factories.brand import BrandFactory
from product.factories.favourite import ProductFavouriteFactory
from product.factories.manufacturer import ManufacturerFactory
from product.factories.product import ProductFactory
from product.models import Manufacturer, Product, ProductTranslation
from tenant.legal_identity import SELLER_SETTING_KEYS
from tests.utils.store_settings import switch_every_feature_on
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db

STORE = {
    "name": "Acme Gadgets",
    "address_line_1": "Tsimiski 10",
    "city": "Thessaloniki",
    "postal_code": "54624",
    "country": "Greece",
    "email": "shop@acme.test",
}


def _set_identity(**fields: str) -> None:
    for field, value in fields.items():
        Setting.objects.update_or_create(
            name=SELLER_SETTING_KEYS[field],
            defaults={
                "value_type": Setting.TYPE_STRING,
                "value_string": value,
            },
        )


def _product(**fields):
    return ProductFactory(
        **{
            "active": True,
            "brand": None,
            "num_images": 0,
            "num_reviews": 0,
            **fields,
        }
    )


def _safety(product: Product):
    response = APIClient().get(reverse("product-detail", args=[product.pk]))
    assert response.status_code == status.HTTP_200_OK
    return response.json()["productSafety"]


def _write_safety(product: Product, **texts: str) -> None:
    for language, text in texts.items():
        row = ProductTranslation.objects.get(
            master=product, language_code=language
        )
        row.safety_information = text
        row.save()


@pytest.fixture
def admin_client():
    switch_every_feature_on()
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


class TestDetailPayload:
    def test_nothing_to_show_is_null(self):
        assert _safety(_product(brand=BrandFactory())) is None

    def test_the_brands_manufacturer(self):
        manufacturer = ManufacturerFactory(website="https://maker.test/")

        assert _safety(
            _product(brand=BrandFactory(manufacturer=manufacturer))
        ) == {
            "manufacturer": {
                "name": manufacturer.name,
                "postalAddress": "Industriestr. 1\n10115 Berlin, Germany",
                "email": manufacturer.email,
                "website": "https://maker.test/",
            },
            "responsiblePerson": None,
            "translations": {},
        }

    def test_the_products_own_manufacturer_wins(self):
        own = ManufacturerFactory()
        product = _product(
            brand=BrandFactory(manufacturer=ManufacturerFactory()),
            manufacturer=own,
        )

        assert _safety(product)["manufacturer"]["name"] == own.name

    def test_a_manufacturer_outside_the_union_has_a_responsible_person(self):
        manufacturer = ManufacturerFactory(outside_eu=True)

        assert _safety(_product(manufacturer=manufacturer))[
            "responsiblePerson"
        ] == {
            "name": manufacturer.responsible_name,
            "postalAddress": "Peiraios 1\n10552 Athens, Greece",
            "email": "safety@importer.test",
            "website": None,
        }

    def test_warnings_in_the_languages_they_are_written_in(self):
        product = _product()
        _write_safety(product, el="<p>Κίνδυνος πνιγμού</p>", en="<p></p>")

        assert _safety(product) == {
            "manufacturer": None,
            "responsiblePerson": None,
            "translations": {
                "el": {"safetyInformation": "<p>Κίνδυνος πνιγμού</p>"}
            },
        }

    def test_an_emptied_editor_is_nothing_to_show(self):
        product = _product()
        _write_safety(product, el="<p>&nbsp;</p>")

        assert _safety(product) is None

    def test_the_manufacturer_costs_the_detail_no_query(self):
        """Joined to the product: neither the product's nor the brand's
        manufacturer costs a query."""
        bare = _product(brand=BrandFactory())
        own = _product(
            brand=BrandFactory(manufacturer=ManufacturerFactory()),
            manufacturer=ManufacturerFactory(),
        )
        brands = _product(
            brand=BrandFactory(manufacturer=ManufacturerFactory())
        )
        _safety(bare)

        counts = []
        for product in (bare, own, brands):
            with CaptureQueriesContext(connection) as queries:
                _safety(product)
            counts.append(len(queries))

        assert counts == [counts[0]] * 3


class TestStoreAsManufacturer:
    def test_shows_the_stores_legal_identity(self):
        _set_identity(**STORE)

        assert _safety(_product(manufacturer=ManufacturerFactory(store=True)))[
            "manufacturer"
        ] == {
            "name": "Acme Gadgets",
            "postalAddress": "Tsimiski 10\n54624 Thessaloniki, Greece",
            "email": "shop@acme.test",
            "website": None,
        }

    @pytest.mark.parametrize(
        ("language", "name"), [("el", "Ελλάδα"), ("en", "Greece")]
    )
    def test_a_country_code_is_named_in_the_answers_language(
        self, language, name
    ):
        country = CountryFactory(alpha_2="GR")
        for code, translated in (("el", "Ελλάδα"), ("en", "Greece")):
            country.set_current_language(code)
            country.name = translated
        country.save()
        _set_identity(**{**STORE, "country": "GR"})
        product = _product(manufacturer=ManufacturerFactory(store=True))

        response = APIClient().get(
            reverse("product-detail", args=[product.pk]),
            headers={"accept-language": language},
        )

        assert (
            response.json()["productSafety"]["manufacturer"]["postalAddress"]
            == f"Tsimiski 10\n54624 Thessaloniki, {name}"
        )

    def test_follows_a_change_of_the_identity(self):
        _set_identity(**STORE)
        product = _product(manufacturer=ManufacturerFactory(store=True))
        _set_identity(name="Acme IKE")

        assert _safety(product)["manufacturer"]["name"] == "Acme IKE"

    @pytest.mark.parametrize(
        "part", ["address_line_1", "city", "postal_code", "country"]
    )
    def test_half_an_address_is_no_address(self, part):
        _set_identity(**{**STORE, part: ""})

        assert _safety(_product(manufacturer=ManufacturerFactory(store=True)))[
            "manufacturer"
        ] == {
            "name": "Acme Gadgets",
            "postalAddress": None,
            "email": "shop@acme.test",
            "website": None,
        }

    def test_an_identity_with_nothing_filled_in_shows_nothing(self):
        _set_identity(**dict.fromkeys(STORE, ""))

        assert (
            _safety(_product(manufacturer=ManufacturerFactory(store=True)))
            is None
        )


class TestOtherPayloads:
    """Only the product page's own payload grows."""

    @pytest.fixture
    def product(self):
        product = _product(
            brand=BrandFactory(manufacturer=ManufacturerFactory())
        )
        _write_safety(product, el="<p>Προσοχή</p>", en="<p>Caution</p>")
        return product

    @pytest.mark.parametrize("name", ["product-list", "product-feed"])
    def test_lists_and_the_feed(self, product, name):
        response = APIClient().get(reverse(name), {"id": product.pk})

        [row] = response.json()["results"]
        assert "productSafety" not in row
        assert "safetyInformation" not in row["translations"]["el"]

    def test_a_favourites_product(self, product):
        user = get_user_model().objects.get(pk=UserAccountFactory().pk)
        ProductFavouriteFactory(user=user, product=product)
        client = APIClient()
        client.force_authenticate(user)

        response = client.get(reverse("product-favourite-list"))

        [row] = response.json()["results"]
        assert "productSafety" not in row["product"]
        assert "safetyInformation" not in row["product"]["translations"]["el"]

    def test_the_variants(self, product):
        response = APIClient().get(
            reverse("product-variants", args=[product.pk])
        )

        [row] = response.json()["variants"]
        assert "safetyInformation" not in row["translations"]["el"]

    def test_the_search_document(self, product):
        document = product.translations.get(
            language_code="el"
        ).meili_serialize()

        assert "Προσοχή" not in str(document)


class TestDatabaseRules:
    @pytest.mark.parametrize(
        "fields",
        [
            {"name": ""},
            {"name": "  "},
            {"postal_address": ""},
            {"postal_address": " \n "},
            {"email": ""},
            {"is_store": True},
            {"responsible_name": "Importer"},
            {"established_in_eu": False},
            {
                "established_in_eu": False,
                "responsible_name": "Importer",
                "responsible_postal_address": "Athens",
            },
            {
                "established_in_eu": False,
                "responsible_name": " ",
                "responsible_postal_address": "Athens",
                "responsible_email": "a@importer.test",
            },
            {
                "established_in_eu": False,
                "responsible_name": "Importer",
                "responsible_postal_address": " \n ",
                "responsible_email": "a@importer.test",
            },
        ],
        ids=lambda fields: "-".join(fields),
    )
    def test_refuses_an_incomplete_or_mixed_row(self, fields):
        with pytest.raises(IntegrityError), transaction.atomic():
            ManufacturerFactory(**fields)

    def test_a_web_address_is_enough_of_an_electronic_address(self):
        manufacturer = ManufacturerFactory(
            email="", website="https://maker.test/"
        )

        manufacturer.full_clean()

    def test_one_row_per_store(self):
        ManufacturerFactory(store=True)

        with pytest.raises(IntegrityError), transaction.atomic():
            ManufacturerFactory(store=True)

    @pytest.mark.parametrize("owner", ["brand", "product"])
    def test_a_manufacturer_in_use_is_not_deleted(self, owner):
        manufacturer = ManufacturerFactory()
        if owner == "brand":
            BrandFactory(manufacturer=manufacturer)
        else:
            _product(manufacturer=manufacturer)

        with pytest.raises(ProtectedError):
            manufacturer.delete()


ADD = "admin:product_manufacturer_add"


@pytest.mark.assert_english
class TestManufacturerAdmin:
    def _errors(self, client, **data) -> dict[str, list[str]]:
        with translation.override("en"):
            response = client.post(
                reverse(ADD), data, headers={"accept-language": "en"}
            )
        assert response.status_code == status.HTTP_200_OK
        assert not Manufacturer.objects.exists()
        return dict(response.context["adminform"].form.errors)

    def test_an_empty_form_names_every_field_the_law_asks_for(
        self, admin_client
    ):
        assert set(self._errors(admin_client)) == {
            "name",
            "postal_address",
            "email",
            "responsible_name",
            "responsible_postal_address",
            "responsible_email",
        }

    def test_the_electronic_address_has_its_own_message(self, admin_client):
        errors = self._errors(admin_client)

        assert (errors["email"], errors["responsible_email"]) == (
            ["Fill in an email or a web address."],
            ["Fill in an email or a web address."],
        )

    @pytest.mark.parametrize("field", ["email", "website"])
    @pytest.mark.parametrize("prefix", ["", "responsible_"])
    def test_a_refused_address_is_not_also_missing(
        self, admin_client, prefix, field
    ):
        details = {
            "name": "Maker",
            "postal_address": "Shenzhen, China",
            "email": "a@maker.test",
            "responsible_name": "Importer",
            "responsible_postal_address": "Athens",
            "responsible_email": "a@importer.test",
        }
        del details[f"{prefix}email"]
        details[f"{prefix}{field}"] = "not an address"

        errors = self._errors(admin_client, **details)

        assert set(errors) == {f"{prefix}{field}"}
        assert len(errors[f"{prefix}{field}"]) == 1

    def test_a_refused_name_is_not_also_missing(self, admin_client):
        errors = self._errors(
            admin_client,
            name="x" * 256,
            postal_address="Berlin",
            email="a@maker.test",
            established_in_eu="on",
        )

        assert set(errors) == {"name"}
        assert len(errors["name"]) == 1

    @pytest.mark.parametrize(
        ("term", "found"),
        [
            ("this store", True),
            ("αυτο το καταστημα", True),
            ("acme", True),
            ("Βόλτ", True),
            ("volt", False),
            ("maker", False),
        ],
    )
    def test_the_stores_row_is_found_by_its_label_and_legal_name(
        self, admin_client, term, found
    ):
        _set_identity(name="Acme Gadgets", distinctive_title="Βολτ")
        store = ManufacturerFactory(store=True)
        maker = ManufacturerFactory(name="Maker")
        language = "en" if term.isascii() else "el"

        with translation.override(language):
            url = reverse("admin:autocomplete")
        response = admin_client.get(
            url,
            {
                "term": term,
                "app_label": "product",
                "model_name": "brand",
                "field_name": "manufacturer",
            },
        )

        expected = {str(store.pk)} if found else set()
        if term == "maker":
            expected = {str(maker.pk)}
        assert {row["id"] for row in response.json()["results"]} == expected

    def test_a_manufacturer_in_the_union_takes_no_responsible_person(
        self, admin_client
    ):
        errors = self._errors(
            admin_client,
            name="Maker",
            postal_address="Berlin",
            email="a@maker.test",
            established_in_eu="on",
            responsible_name="Importer",
        )

        assert set(errors) == {"responsible_name"}

    def test_the_store_takes_no_details(self, admin_client):
        errors = self._errors(admin_client, is_store="on", name="Acme")

        assert set(errors) == {"name"}

    def test_saves_one_outside_the_union(self, admin_client):
        response = admin_client.post(
            reverse(ADD),
            {
                "name": "Maker",
                "postal_address": "1 Factory Road\nShenzhen, China",
                "website": "https://maker.test/",
                "responsible_name": "Importer",
                "responsible_postal_address": "Athens",
                "responsible_email": "safety@importer.test",
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert str(Manufacturer.objects.get()) == "Maker (Importer)"

    def test_the_stores_page_says_what_is_missing(self, admin_client):
        _set_identity(**{**STORE, "city": "", "email": ""})
        manufacturer = ManufacturerFactory(store=True)

        response = admin_client.get(
            reverse(
                "admin:product_manufacturer_change", args=[manufacturer.pk]
            ),
            headers={"accept-language": "en"},
        )

        html = response.content.decode()
        assert "Acme Gadgets" in html
        assert "Tsimiski 10" not in html
        assert "Missing from the store settings: City, Contact email." in html

    def test_the_stores_page_with_a_whole_identity_misses_nothing(
        self, admin_client
    ):
        _set_identity(**STORE)
        manufacturer = ManufacturerFactory(store=True)

        html = admin_client.get(
            reverse(
                "admin:product_manufacturer_change", args=[manufacturer.pk]
            ),
            headers={"accept-language": "en"},
        ).content.decode()

        assert "54624 Thessaloniki, Greece" in html
        assert "Missing from the store settings" not in html


def test_the_product_list_filter_counts_the_brands_manufacturer(admin_client):
    without = _product()
    brand_without = _product(brand=BrandFactory())
    _product(manufacturer=ManufacturerFactory())
    _product(brand=BrandFactory(manufacturer=ManufacturerFactory()))
    # Soft-deleted, so still on the list: the dashboard does not count it.
    _product().delete()

    response = admin_client.get(
        reverse("admin:product_product_changelist"),
        {"manufacturer": "missing"},
    )

    assert set(response.context["cl"].queryset) == {without, brand_without}


def test_the_product_and_brand_forms_offer_the_fields(admin_client):
    product = _product(brand=BrandFactory())

    form = (
        admin_client.get(
            reverse("admin:product_product_change", args=[product.pk])
        )
        .context["adminform"]
        .form
    )
    assert {"manufacturer", "safety_information"} <= set(form.fields)

    form = (
        admin_client.get(
            reverse("admin:product_brand_change", args=[product.brand.pk])
        )
        .context["adminform"]
        .form
    )
    assert "manufacturer" in form.fields


def test_the_translations_write_leaves_the_safety_information(admin_client):
    """The write API does not know the field, so an update of the other
    texts keeps it."""
    product = _product()
    _write_safety(product, el="<p>Προσοχή</p>")
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))

    response = client.patch(
        reverse("product-detail", args=[product.pk]),
        {"translations": {"el": {"name": "Νέο όνομα"}}},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    row = ProductTranslation.objects.get(master=product, language_code="el")
    assert (row.name, row.safety_information) == (
        "Νέο όνομα",
        "<p>Προσοχή</p>",
    )
