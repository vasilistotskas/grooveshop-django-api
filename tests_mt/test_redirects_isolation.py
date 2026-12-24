"""Redirects, in two real store schemas.

Each store has its own: the same old address leads somewhere else in each, a
save moves only its own store's chain, and a store's map names only its own
redirects. The main suite has no tenant schemas.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.contrib import messages
from django.contrib.admin import site as admin_site
from django.db import connection
from django.test import RequestFactory
from django.urls import reverse
from django.utils import translation
from django_tenants.utils import tenant_context
from rest_framework.test import APIClient

from redirects import services
from redirects.models import Redirect
from tenant.models import Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def two_stores(mt_tenant, mt_tenant_b):
    yield mt_tenant, mt_tenant_b

    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            Redirect.objects.all().delete()


def _map(tenant) -> dict:
    host = tenant.domains.get(is_primary=True).domain
    response = APIClient().get(
        reverse("redirects:redirect-map"), HTTP_HOST=host
    )
    assert response.status_code == 200
    return response.json()


def test_each_store_has_its_own_redirects(two_stores):
    first, second = two_stores
    with tenant_context(first):
        services.import_redirects("/old /in-first", permanent=True)
    with tenant_context(second):
        services.import_redirects("/old /in-second", permanent=False)
        # Moves nothing of the first store, whose "/old" leads elsewhere.
        moved = services.import_redirects(
            "/in-first /elsewhere", permanent=True
        )

    assert moved == services.ImportResult(created=1)
    assert _map(first) == {"/old": {"to": "/in-first", "permanent": True}}
    assert _map(second) == {
        "/old": {"to": "/in-second", "permanent": False},
        "/in-first": {"to": "/elsewhere", "permanent": True},
    }


class TestTheStoreFormWarnsOfLoops:
    """The platform changes a store's languages from ``public``, where no
    store's redirects are."""

    @pytest.fixture(autouse=True)
    def _english(self):
        with translation.override("en"):
            yield

    @pytest.fixture
    def greek_only(self, two_stores):
        tenant = Tenant.objects.get(pk=two_stores[0].pk)
        languages = tenant.available_locales
        Tenant.objects.filter(pk=tenant.pk).update(available_locales=["el"])
        tenant.refresh_from_db()
        yield tenant
        connection.set_schema_to_public()
        Tenant.objects.filter(pk=tenant.pk).update(available_locales=languages)

    def warnings(self, tenant, **changed) -> list[tuple[int, str]]:
        """What saving *changed* in the store's form tells staff."""
        model_admin = admin_site._registry[Tenant]
        for name, value in changed.items():
            setattr(tenant, name, value)
        with mock.patch.object(model_admin, "message_user") as told:
            model_admin.save_model(
                RequestFactory().post("/admin/"),
                tenant,
                mock.Mock(changed_data=list(changed)),
                True,
            )
        assert connection.schema_name == "public"
        return [
            (told_of.kwargs["level"], told_of.args[1])
            for told_of in told.call_args_list
        ]

    def loops(self, tenant, *names: str) -> None:
        with tenant_context(tenant):
            for name in names:
                services.import_redirects(f"/{name} /{name}2", permanent=False)
                services.import_redirects(
                    f"/en/{name}2 /en/{name}", permanent=True
                )

    def test_a_language_that_makes_a_loop(self, greek_only):
        self.loops(greek_only, "x")

        assert self.warnings(greek_only, available_locales=["el", "en"]) == [
            (
                messages.WARNING,
                (
                    "In the store's new languages 2 redirects send visitors "
                    "round in a loop: /en/x2, /x. Change them or switch them "
                    "off in the store's admin, under Content, Redirects."
                ),
            )
        ]

    def test_only_the_first_are_named(self, greek_only):
        self.loops(greek_only, "a", "b", "c")

        [(_, text)] = self.warnings(greek_only, available_locales=["el", "en"])

        assert (
            "6 redirects send visitors round in a loop: /a, /b, /c, /en/a2, "
            "/en/b2, …. Change them"
        ) in text

    def test_nothing_to_say(self, greek_only, two_stores):
        # The other store's loop is its own.
        self.loops(two_stores[1], "x")

        assert self.warnings(greek_only, available_locales=["el", "en"]) == []

    def test_another_field_asks_nothing(self, greek_only):
        self.loops(greek_only, "x")
        Tenant.objects.filter(pk=greek_only.pk).update(
            available_locales=["el", "en"]
        )
        greek_only.refresh_from_db()

        assert self.warnings(greek_only, store_name="Renamed") == []

    def test_a_row_with_no_redirects_of_its_own_is_not_asked(
        self, mt_public_tenant
    ):
        """The platform's row, and a store whose schema was never made."""
        bare = Tenant(
            schema_name="mt_no_schema",
            name="No schema",
            slug="mt-no-schema",
            owner_email="none@example.com",
        )
        bare.auto_create_schema = False
        bare.save()

        for tenant in (mt_public_tenant, bare):
            assert self.warnings(tenant, available_locales=["el", "en"]) == []
