"""A row can go, with its parent or by a colleague, after the request that
deletes it has read it."""

from typing import Any

import pytest
from django.contrib import admin as django_admin
from django.contrib import messages
from django.contrib.admin.models import DELETION, LogEntry
from django.db import transaction
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from admin.base import AlreadyGone, BaseModelAdmin
from admin.platform_site import platform_admin_site
from blog.admin.category import BlogCategoryAdmin
from blog.factories.category import BlogCategoryFactory
from blog.views.category import BlogCategoryViewSet
from product.admin.attribute_value import AttributeValueAdmin
from product.admin.brand import BrandAdmin
from product.admin.category import ProductCategoryAdmin
from product.factories.attribute import AttributeFactory
from product.factories.attribute_value import AttributeValueFactory
from product.factories.brand import BrandFactory
from product.factories.category import ProductCategoryFactory
from product.views.attribute_value import AttributeValueViewSet
from product.views.category import ProductCategoryViewSet
from tag.admin import TagAdmin
from tag.factories.tag import TagFactory
from tag.views import TagViewSet
from tenant.enum import TenantMembershipRole
from tests.integration.texts.conftest import staff_client
from tests.utils.admin_rows import builder_for
from tests.utils.concurrency import in_thread
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.assert_english,
]

#: As long as the other deletion may take.
SECONDS = 15


def _child(factory: Any) -> tuple[Any, Any]:
    parent = factory()
    return factory(parent=parent), parent


def _itself(factory: Any) -> tuple[Any, Any]:
    row = factory()
    return row, type(row).objects.get(pk=row.pk)


def _value() -> tuple[Any, Any]:
    attribute = AttributeFactory()
    return AttributeValueFactory(attribute=attribute), attribute


#: The row to delete with what goes first, its API's URL and view, its admin.
#: A brand has no place in a list, and no deletion in the API.
ROWS = {
    "product-category": (
        lambda: _child(ProductCategoryFactory),
        "product-category-detail",
        ProductCategoryViewSet,
        ProductCategoryAdmin,
    ),
    "blog-category": (
        lambda: _child(BlogCategoryFactory),
        "blog-category-detail",
        BlogCategoryViewSet,
        BlogCategoryAdmin,
    ),
    "attribute-value": (
        _value,
        "product-attribute-value-detail",
        AttributeValueViewSet,
        AttributeValueAdmin,
    ),
    "tag": (lambda: _itself(TagFactory), "tag-detail", TagViewSet, TagAdmin),
    "brand": (
        lambda: _itself(BrandFactory),
        None,
        None,
        BrandAdmin,
    ),
}


def built(names):
    return pytest.mark.parametrize(
        "case", [ROWS[name] for name in names], ids=names
    )


def delete_after_lookup(monkeypatch, view, first):
    """*first* goes on a connection of its own, once the request has read
    its row."""
    lookup, delete, failures = view.get_object, first.delete, []

    def get_object(self, *args, **kwargs):
        row = lookup(self, *args, **kwargs)
        if first.pk is not None:
            in_thread(delete, failures).finish(SECONDS)
        assert failures == []
        return row

    monkeypatch.setattr(view, "get_object", get_object)


@built(ROWS)
def test_the_instance_deletes_nothing(case):
    row, first = case[0]()
    stale = type(row).objects.get(pk=row.pk)
    first.delete()

    assert stale.delete() == (0, {})


@built([name for name, (_, url, *_) in ROWS.items() if url])
def test_the_api_answers_404(case, monkeypatch):
    build, url, view, _admin = case
    row, first = build()
    delete_after_lookup(monkeypatch, view, first)
    client = APIClient()
    client.force_authenticate(
        user=UserAccountFactory(
            num_addresses=0, is_superuser=True, is_staff=True
        )
    )

    response = client.delete(
        reverse(url, args=[row.pk]), HTTP_ACCEPT_LANGUAGE="en"
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {"detail": "Not found.", "code": "not_found"}


@pytest.fixture
def owner():
    tenant = store_tenant("already_deleted")
    previous = bind_store_tenant(tenant)
    try:
        yield staff_client(tenant, TenantMembershipRole.OWNER)[0]
    finally:
        unbind_store_tenant(previous)


@built(ROWS)
def test_the_admin_says_so_and_records_no_deletion(owner, case, monkeypatch):
    build, _url, _view, admin = case
    row, first = build()
    opts = row._meta
    delete_after_lookup(monkeypatch, admin, first)
    url = reverse(
        f"admin:{opts.app_label}_{opts.model_name}_delete", args=[row.pk]
    )

    response = owner.post(url, {"post": "yes"}, HTTP_ACCEPT_LANGUAGE="en")

    assert response.status_code == status.HTTP_302_FOUND
    assert response.url == reverse("admin:index")
    assert [
        (m.level, str(m)) for m in messages.get_messages(response.wsgi_request)
    ] == [
        (
            messages.WARNING,
            f"{opts.verbose_name} with ID “{row.pk}” doesn’t exist."
            + " Perhaps it was deleted?",
        )
    ]
    assert not LogEntry.objects.filter(
        action_flag=DELETION,
        object_id=str(row.pk),
        content_type__model=opts.model_name,
    ).exists()


def _admins_that_delete_their_own_way() -> list[Any]:
    """Those with a ``delete_model`` of their own, on both sites."""
    return [
        model_admin
        for site in (django_admin.site, platform_admin_site)
        for model_admin in site._registry.values()
        if isinstance(model_admin, BaseModelAdmin)
        and type(model_admin).delete_model is not BaseModelAdmin.delete_model
    ]


@pytest.mark.parametrize(
    "model_admin",
    _admins_that_delete_their_own_way(),
    ids=lambda each: type(each).__name__,
)
def test_no_admin_loses_the_count_of_what_it_deleted(model_admin):
    model = model_admin.model
    build = builder_for(model)
    assert build is not None
    build()
    row = model._base_manager.order_by("-pk").first()
    older_page = model._base_manager.get(pk=row.pk)
    # In a transaction, as the delete page is.
    with transaction.atomic():
        model_admin.delete_model(None, row)

    with pytest.raises(AlreadyGone), transaction.atomic():
        model_admin.delete_model(None, older_page)
