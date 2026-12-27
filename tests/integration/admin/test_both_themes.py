"""Every kind of admin page reads in the light and in the dark theme.

One page of each kind, rendered for a store's owner and for the platform's
operator and read in Chrome (``tests/utils/contrast.py``): a class no stylesheet
has, a colour written into the markup, a part of Unfold made for one theme and a
step of the palette that is wrong in one all end as a text that has no contrast,
and this names it.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from django.contrib import admin
from django.template import engines
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import translation

from admin.reports import COMPARE_YEAR
from country.models import Country
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from product.enum.review import ReviewStatus
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.factories.review import ProductReviewFactory
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tests.utils.contrast import (
    PHONE,
    WIDE,
    AdminPage,
    built_stylesheet,
    faults,
)
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.turnover import snapshot_sale
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

# Every variant of the parts that pages are made of, on one page: which of them
# a real page shows depends on the rows it happens to have.
PARTS = """
{% extends "admin/base_site.html" %}{% load unfold %}
{% block content %}
{% for variant in variants %}
    {% include "unfold/helpers/label.html" with text=variant %}
    {% include "unfold/helpers/badge.html" with value=variant %}
    {% component "unfold/components/button.html" with variant=variant %}{{ variant }}{% endcomponent %}
{% endfor %}
{% for level in levels %}
    {% with "unfold/helpers/messages/"|add:level|add:".html" as template %}
        {% include template with message=level %}
    {% endwith %}
{% endfor %}
{% include "unfold/helpers/tab_error_count.html" with errors_count=2 %}
{% component "unfold/components/link.html" with href="#" icon="open_in_new" %}link{% endcomponent %}
<div class="prose">{{ text|safe }}</div>
{% endblock %}
"""
VARIANTS = ["default", "primary", "info", "success", "warning", "danger"]
LEVELS = ["primary", "info", "success", "warning", "error"]
TEXT = "<h2>a</h2><p>b <a href='#'>c</a> <strong>d</strong> <code>e</code></p>"


@pytest.fixture(scope="module")
def stylesheet(tmp_path_factory):
    return built_stylesheet(tmp_path_factory.mktemp("css"))


@pytest.fixture(autouse=True)
def _greek():
    with translation.override("el"):
        yield


@pytest.fixture
def store():
    tenant = store_tenant("both_themes")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


def _signed_in(user) -> Client:
    client = Client(headers={"accept-language": "el"})
    client.force_login(user, backend=PLATFORM_STAFF_BACKEND_PATH)
    return client


def _page(response, *, size=WIDE, name="", dialog="") -> AdminPage:
    assert response.status_code == 200
    return AdminPage(
        name=name or response.request["PATH_INFO"],
        html=response.content.decode(),
        size=size,
        dialog=dialog,
    )


def _sale():
    order = OrderFactory(
        num_order_items=1,
        status=OrderStatus.DELIVERED,
        payment_status=PaymentStatus.COMPLETED,
    )
    return snapshot_sale(order, datetime(2026, 3, 15, 12, tzinfo=UTC))


def test_a_store_owners_pages_read_in_both_themes(store, stylesheet):
    order = _sale()
    for status in OrderStatus:
        OrderFactory(num_order_items=1, status=status)
    product = ProductFactory()
    ProductReviewFactory(product=product, status=ReviewStatus.NEW)
    category = ProductCategoryFactory()
    owner = _signed_in(
        store_staff(store, role=TenantMembershipRole.OWNER, is_active=True)
    )

    def get(name, *args, **query):
        return owner.get(reverse(f"admin:{name}", args=args), query)

    dashboard = get("index")
    pages = [
        _page(dashboard),
        _page(dashboard, size=PHONE, name="the dashboard on a phone"),
        _page(
            get("order_order_changelist"), size=PHONE, name="orders on a phone"
        ),
        *(
            _page(response)
            for response in (
                get("order_order_changelist"),
                get("order_order_change", order.pk),
                get("order_order_history", order.pk),
                get("product_product_change", product.pk),
                get("product_product_stock_history", product.pk),
                # Its number of new reviews stands on the open menu entry.
                get("product_productreview_changelist"),
                get("product_productcategory_change", category.pk),
                get("product_productcategory_delete", category.pk),
                owner.post(reverse("admin:product_productcategory_add")),
                get("product_product_import_file"),
                get("extra_settings_setting_changelist"),
                get(
                    "turnover",
                    start="2026-01-01",
                    end="2026-12-31",
                    bucket="month",
                    compare=COMPARE_YEAR,
                ),
                get("clear-cache"),
                get("whats-new"),
            )
        ),
        _page(
            dashboard,
            name="a dialog",
            dialog=get("product_product_export_list").content.decode(),
        ),
        _page(Client().get(reverse("admin:login")), name="the login"),
        AdminPage(
            name="the parts of a page",
            html=engines["django"]
            .from_string(PARTS)
            .render(
                {
                    **admin.site.each_context(dashboard.wsgi_request),
                    "variants": VARIANTS,
                    "levels": LEVELS,
                    "text": TEXT,
                },
                dashboard.wsgi_request,
            ),
            size=WIDE,
        ),
    ]

    found = faults(pages, stylesheet)
    assert not found, "\n".join(found)


@override_settings(ROOT_URLCONF="tenant.urls_public")
def test_the_platforms_pages_read_in_both_themes(stylesheet):
    tenant = store_tenant("both_themes")
    operator = _signed_in(UserAccountFactory(admin=True))
    # More rows than a page has: the list then offers to choose them all.
    assert Country.objects.count() > 100

    pages = [
        _page(operator.get(reverse(f"platform_admin:{name}", args=args)))
        for name, *args in (
            ("index",),
            ("tenant_tenant_changelist",),
            ("tenant_tenant_change", tenant.pk),
            ("country_country_changelist",),
        )
    ]

    found = faults(pages, stylesheet)
    assert not found, "\n".join(found)


def test_the_reading_names_what_does_not_read(stylesheet):
    """The proof that the lists above are empty for a reason: one text that is
    weak in each theme, one in a closed part, one only under the pointer, the
    hint of a field and an icon, and next to them two that read."""
    login = Client().get(reverse("admin:login")).content.decode()
    weak = """
      <p class="text-base-300 dark:text-base-700">weak</p>
      <p hidden class="text-base-300 dark:text-base-700">closed</p>
      <p class="text-base-700 hover:bg-base-700 dark:text-base-200">pointed</p>
      <input class="placeholder-base-300 dark:bg-white" placeholder="hint">
      <span class="material-symbols-outlined text-base-300">inbox</span>
      <p class="text-base-700 dark:text-base-200">strong</p>
      <p class="cursor-not-allowed text-base-300">off</p>
    """

    found = faults(
        [
            AdminPage(
                name="page",
                html=login.replace("</form>", f"</form>{weak}"),
                size=WIDE,
            )
        ],
        stylesheet,
    )

    by_axe = [fault for fault in found if ": axe: " in fault]
    assert {fault.split(": axe: ")[0] for fault in by_axe} == {
        "page, light",
        "page, dark",
    }
    always = ["closed", "hint", "weak"]
    assert {
        state: sorted(
            re.search(r'"(.+)"', fault)[1]
            for fault in found
            if fault not in by_axe and fault.startswith(f"{state}: ")
        )
        for state in (
            "page, light",
            "page, light, pointed at",
            "page, dark",
            "page, dark, pointed at",
        )
    } == {
        "page, light": sorted([*always, "inbox"]),
        "page, light, pointed at": sorted([*always, "inbox", "pointed"]),
        "page, dark": always,
        "page, dark, pointed at": always,
    }
