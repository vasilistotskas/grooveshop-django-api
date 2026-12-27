"""A parent can take a child with it after the delete request read it."""

import pytest
from django.contrib import messages
from django.contrib.admin.models import DELETION, LogEntry
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from blog.admin.category import BlogCategoryAdmin
from blog.factories.category import BlogCategoryFactory
from blog.views.category import BlogCategoryViewSet
from product.admin.category import ProductCategoryAdmin
from product.factories.category import ProductCategoryFactory
from product.views.category import ProductCategoryViewSet
from tenant.enum import TenantMembershipRole
from tests.integration.texts.conftest import staff_client
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

GONE = "This category has already been deleted."


@pytest.fixture(params=[ProductCategoryFactory, BlogCategoryFactory])
def branch(request):
    factory = request.param
    parent = factory()
    child = factory(parent=parent)
    return parent, child


def test_stale_instance_deletes_nothing(branch):
    parent, child = branch
    stale = type(child).objects.get(pk=child.pk)
    parent.delete()

    assert stale.delete() == (0, {})


def delete_parent_after_lookup(monkeypatch, view, parent):
    lookup = view.get_object

    def get_object(self, *args, **kwargs):
        child = lookup(self, *args, **kwargs)
        parent.delete()
        return child

    monkeypatch.setattr(view, "get_object", get_object)


def test_api_reports_missing_child(branch, monkeypatch):
    parent, child = branch
    app = child._meta.app_label
    view = {"product": ProductCategoryViewSet, "blog": BlogCategoryViewSet}[app]
    delete_parent_after_lookup(monkeypatch, view, parent)
    client = APIClient()
    client.force_authenticate(
        user=UserAccountFactory(
            num_addresses=0, is_superuser=True, is_staff=True
        )
    )

    response = client.delete(
        reverse(f"{app}-category-detail", args=[child.pk]),
        HTTP_ACCEPT_LANGUAGE="en",
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {"detail": GONE, "code": "not_found"}


@pytest.fixture
def owner():
    tenant = store_tenant("category_delete")
    previous = bind_store_tenant(tenant)
    try:
        yield staff_client(tenant, TenantMembershipRole.OWNER)[0]
    finally:
        unbind_store_tenant(previous)


def test_admin_reports_missing_child(owner, branch, monkeypatch):
    parent, child = branch
    opts = child._meta
    view = {"product": ProductCategoryAdmin, "blog": BlogCategoryAdmin}[
        opts.app_label
    ]
    delete_parent_after_lookup(monkeypatch, view, parent)
    url = reverse(
        f"admin:{opts.app_label}_{opts.model_name}_delete", args=[child.pk]
    )

    response = owner.post(url, {"post": "yes"}, HTTP_ACCEPT_LANGUAGE="en")

    assert response.status_code == status.HTTP_302_FOUND
    assert response.url == reverse("admin:index")
    assert [
        (m.level, str(m)) for m in messages.get_messages(response.wsgi_request)
    ] == [(messages.WARNING, GONE)]
    assert not LogEntry.objects.filter(
        action_flag=DELETION,
        object_id=str(child.pk),
        content_type__model=opts.model_name,
    ).exists()
