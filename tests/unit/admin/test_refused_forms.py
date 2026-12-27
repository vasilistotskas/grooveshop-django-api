"""A form that is refused says so on its page: it never ends in an error.

What a ``clean`` or a save reads may be missing: the form refused it, the row
is not there yet, or the box was emptied.
"""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.contrib.admin.utils import flatten_fieldsets
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from admin.platform_site import platform_admin_site
from blog.models.series import BlogSeries
from country.factories import CountryFactory
from country.models import Country
from loyalty.factories import LoyaltyTierFactory
from order.factories.order import OrderFactory
from order.models.item import OrderItem
from region.factories import RegionFactory
from region.models import Region
from shipping.models import ShippingProvider, ShippingZone
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.unit.admin.test_changelist_query_growth import _registered
from tests.utils.admin_forms import browser_posts, submit_change_page
from tests.utils.store_settings import switch_every_feature_on
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


#: Refused on its page; saved, when there is nothing it must be given; or not
#: a record that anyone adds.
ANSWERS = {200, 302, 403, 405}


@pytest.fixture
def client():
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


def _add_url(namespace, model) -> str:
    return reverse(
        f"{namespace}:{model._meta.app_label}_{model._meta.model_name}_add"
    )


@pytest.mark.parametrize(
    "model", _registered(), ids=lambda model: model._meta.label
)
def test_an_empty_new_record_of_the_store_is_answered(client, model):
    switch_every_feature_on()

    response = client.post(_add_url("admin", model), {})

    assert response.status_code in ANSWERS


@pytest.mark.urls("tenant.urls_public")
@pytest.mark.parametrize(
    "model",
    list(platform_admin_site._registry),
    ids=lambda model: model._meta.label,
)
def test_an_empty_new_record_of_the_platform_is_answered(client, model):
    response = client.post(_add_url("platform_admin", model), {})

    assert response.status_code in ANSWERS


@pytest.mark.parametrize(("name", "status"), [("", 200), ("Ελιές", 302)])
def test_a_new_blog_series(client, name, status):
    response = submit_change_page(
        client, reverse("admin:blog_blogseries_add"), name=name
    )

    assert response.status_code == status
    assert BlogSeries.objects.count() == (1 if name else 0)
    if not name:
        assert list(response.context["adminform"].form.errors) == ["name"]


def test_a_new_shipping_zone_without_a_country(client):
    before = ShippingZone.objects.count()

    response = submit_change_page(
        client, reverse("admin:shipping_shippingzone_add"), country=""
    )

    assert response.status_code == 200
    errors = response.context["adminform"].form.errors
    assert sorted(errors) == ["country", "name"]
    assert ShippingZone.objects.count() == before


def test_an_order_line_without_a_product():
    line = OrderItem(order=OrderFactory(num_order_items=0), quantity=1)

    with pytest.raises(ValidationError) as refused:
        line.full_clean()

    assert "product" in refused.value.error_dict


@pytest.mark.parametrize("typed", ["", "null"])
def test_an_emptied_json_box_is_what_a_new_row_starts_with(client, typed):
    provider = ShippingProvider.objects.create(
        code="van", name="Van", metadata={"key": "value"}
    )

    url = reverse("admin:shipping_shippingprovider_change", args=[provider.pk])
    response = client.post(
        url, browser_posts(client.get(url)) | {"metadata": [typed]}
    )

    assert response.status_code == 302
    provider.refresh_from_db()
    assert provider.metadata == {}


@pytest.mark.parametrize(
    ("factory", "model", "key"),
    [(RegionFactory, Region, "alpha"), (CountryFactory, Country, "alpha_2")],
)
def test_the_key_of_a_saved_row_is_not_a_box(client, factory, model, key):
    """Typed anew it renamed nothing: Django inserted a second row, and the
    database refused its uuid."""
    row = factory()
    before = model.objects.count()
    page = f"admin:{model._meta.app_label}_{model._meta.model_name}"
    url = reverse(f"{page}_change", args=[row.pk])

    assert key not in client.get(url).context["adminform"].form.fields
    response = submit_change_page(client, url, **{key: "ZZ"})

    assert response.status_code == 302
    assert model.objects.count() == before
    # A new one is given its key.
    new = client.get(reverse(f"{page}_add")).context["adminform"].form
    assert key in new.fields


def test_a_number_the_database_gives_is_no_row_of_the_page(client):
    tier = LoyaltyTierFactory()
    url = reverse("admin:loyalty_loyaltytier_change", args=[tier.pk])

    page = client.get(url).context["adminform"]

    assert "id" not in flatten_fieldsets(page.fieldsets)


@pytest.mark.parametrize(
    "label",
    [
        "order.OrderHistory",
        "order.OrderItemHistory",
        "order.StockLog",
        "shipping_acs.AcsPickupList",
    ],
)
def test_a_record_of_what_happened_is_not_added_by_hand(client, label):
    (model,) = [
        each for each in admin.site._registry if each._meta.label == label
    ]

    assert client.get(_add_url("admin", model)).status_code == 403
