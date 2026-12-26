"""The store admin's sidebar, built per request (``admin.navigation``).

Each entry is decided by the user's permissions, the store's plan and
settings, and its active carriers; these tests pin every rule from the
module docstring, plus the site menu that is left to the ops consoles.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from django.contrib import admin as django_admin
from django.test import RequestFactory, override_settings
from django.urls import resolve
from django.utils import timezone, translation
from unfold.settings import get_config

from admin import navigation
from admin.dashboard.store.widgets import StoreAttention
from admin.navigation import ops_site_dropdown, store_sidebar
from admin.platform_site import platform_admin_site
from order.enum.status import OrderStatus
from order.factories.order import OrderFactory
from shipping.models import ShippingProvider
from shipping_acs import attention_rows
from tenant.enum import TenantMembershipRole
from tenant.role_scopes import store_app_labels
from tests.utils.staff import (
    bind_store_tenant,
    stamp_platform_identity,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import (
    switch_every_feature_on,
    switch_store_settings,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _english():
    """Titles are compared in English."""
    with translation.override("en"):
        yield


ALL_PLANS = {
    "loyalty_enabled": True,
    "promotions_enabled": True,
    "gift_cards_enabled": True,
    "b2b_enabled": True,
    "recommendations_enabled": True,
    "blog_enabled": True,
}
ALL_SETTINGS = {
    "LOYALTY_ENABLED": True,
    "PROMOTIONS_ENABLED": True,
    "GIFT_CARDS_ENABLED": True,
    "B2B_WHOLESALE_ENABLED": True,
    "PRODUCT_SUGGESTIONS_ENABLED": True,
    "PRODUCT_REVIEWS_ENABLED": True,
    "BLOG_COMMENTS_ENABLED": True,
    "FAVOURITES_ENABLED": True,
    "NEWSLETTER_ENABLED": True,
    "FEEDBACK_ENABLED": True,
}


class _Switches(dict):
    """The store settings, written as rows as a test sets them."""

    def __setitem__(self, name, value):
        super().__setitem__(name, value)
        switch_store_settings(**{name: value})


@pytest.fixture
def settings_values():
    """The store settings every feature reads, all on by default."""
    switches = _Switches()
    for name, value in ALL_SETTINGS.items():
        switches[name] = value
    switch_every_feature_on()
    return switches


@pytest.fixture
def carriers():
    for code in ("acs", "boxnow"):
        ShippingProvider.objects.update_or_create(
            code=code, defaults={"name": code.upper(), "is_active": True}
        )
    return ShippingProvider.objects.filter(code__in=("acs", "boxnow"))


def _bound(**plans: bool):
    tenant = store_tenant("nav_store", **{**ALL_PLANS, **plans})
    return tenant, bind_store_tenant(tenant)


def _sidebar(user) -> list[dict[str, Any]]:
    request = RequestFactory().get("/admin/")
    request.user = user
    return store_sidebar(request)


def _entries(navigation) -> dict[str, dict[str, Any]]:
    """Every entry by title, sub-menu entries included. A sub-menu and
    its first entry often share a title; the sub-menu is kept."""
    found: dict[str, dict[str, Any]] = {}

    def walk(items):
        for item in items:
            found.setdefault(str(item["title"]), item)
            walk(item.get("items", []))

    for group in navigation:
        walk(group["items"])
    return found


def _superuser():
    return stamp_platform_identity(UserAccountFactory(admin=True))


class TestFeatures:
    def test_every_feature_on_lists_every_page_the_sidebar_declares(
        self, settings_values, carriers, monkeypatch
    ):
        """Derived from the sidebar itself, not a list of titles: every
        model page it declares (``_page``) is recorded, and with every
        feature on and a superuser looking, none may come back hidden. A
        rule that hides an entry by mistake fails here; adding or removing
        an entry needs no edit."""
        declared: list[tuple[str, str, Any]] = []
        real = navigation._page

        def recording(request, label, title, icon="", **extra):
            item = real(request, label, title, icon, **extra)
            declared.append((label, str(title), item))
            return item

        monkeypatch.setattr(navigation, "_page", recording)
        _tenant, previous = _bound()
        try:
            entries = _entries(_sidebar(_superuser()))
        finally:
            unbind_store_tenant(previous)

        assert declared
        assert [
            (label, title) for label, title, item in declared if not item
        ] == []
        for _label, title, _item in declared:
            assert title in entries, title

    def test_every_feature_on_shows_no_off_badge(
        self, settings_values, carriers
    ):
        _tenant, previous = _bound()
        try:
            entries = _entries(_sidebar(_superuser()))
        finally:
            unbind_store_tenant(previous)

        assert [
            title
            for title, entry in entries.items()
            if entry.get("badge") == "Off"
        ] == []

    def test_a_feature_off_the_plan_is_not_listed(
        self, settings_values, carriers
    ):
        _tenant, previous = _bound(
            loyalty_enabled=False,
            gift_cards_enabled=False,
            b2b_enabled=False,
            blog_enabled=False,
        )
        try:
            entries = _entries(_sidebar(_superuser()))
        finally:
            unbind_store_tenant(previous)

        for title in ("Loyalty", "Gift Cards", "Wholesale", "Blog"):
            assert title not in entries, title

    def test_setup_pages_stay_marked_off_while_only_the_setting_is_off(
        self, settings_values, carriers
    ):
        settings_values["LOYALTY_ENABLED"] = False
        settings_values["PROMOTIONS_ENABLED"] = False
        _tenant, previous = _bound()
        try:
            entries = _entries(_sidebar(_superuser()))
        finally:
            unbind_store_tenant(previous)

        # Points Transactions hold nothing, so the menu is its one page.
        assert entries["Loyalty Tiers"]["badge"] == "Off"
        assert entries["Promotions"]["badge"] == "Off"
        assert entries["Gift Cards"].get("badge") != "Off"

    def test_pages_that_only_receive_shopper_input_go_with_their_setting(
        self, settings_values, carriers
    ):
        for key in (
            "PRODUCT_REVIEWS_ENABLED",
            "FEEDBACK_ENABLED",
            "NEWSLETTER_ENABLED",
            "FAVOURITES_ENABLED",
            "BLOG_COMMENTS_ENABLED",
        ):
            settings_values[key] = False
        _tenant, previous = _bound()
        try:
            entries = _entries(_sidebar(_superuser()))
        finally:
            unbind_store_tenant(previous)

        for title in (
            "Reviews",
            "Feedback",
            "Newsletter",
            "Favourites",
            "Blog Comments",
        ):
            assert title not in entries, title
        assert "Blog Posts" in entries

    def test_an_inactive_carrier_is_not_listed(self, settings_values, carriers):
        carriers.filter(code="boxnow").update(is_active=False)
        _tenant, previous = _bound()
        try:
            entries = _entries(_sidebar(_superuser()))
        finally:
            unbind_store_tenant(previous)

        assert "ACS Shipments" in entries
        assert "BoxNow Shipments" not in entries
        assert "BoxNow Lockers" not in entries
        # One pickup-point list left: listed in the sub-menu's place.
        assert "Pickup Points" not in entries
        assert "ACS Stations" in entries
        assert "items" not in entries["ACS Stations"]

    def test_the_carrier_menus_keep_the_order_staff_know(
        self, settings_values, carriers
    ):
        _tenant, previous = _bound()
        try:
            navigation = _sidebar(_superuser())
        finally:
            unbind_store_tenant(previous)

        def menu(title):
            found = []

            def walk(items):
                for item in items:
                    if str(item["title"]) == title and item.get("items"):
                        found.append([str(i["title"]) for i in item["items"]])
                    walk(item.get("items", []))

            for group in navigation:
                walk(group["items"])
            return found[0]

        shipping = next(
            group for group in navigation if str(group["title"]) == "Shipping"
        )
        assert [str(item["title"]) for item in shipping["items"]] == [
            "ACS Shipments",
            "ACS vouchers matching no order",
            "ACS voucher holds",
            "BoxNow Shipments",
        ]
        assert menu("Pickup Points") == ["BoxNow Lockers", "ACS Stations"]
        audit = menu("Audit & Logs")
        assert [t for t in audit if "ACS" in t or "BoxNow" in t] == [
            "BoxNow Events",
            "ACS Tracking Events",
            "ACS API Calls",
        ]
        assert [t for t in menu("Reconciliation") if "ACS" in t] == [
            "ACS Pickup Lists",
            "ACS Pickup List Runs",
            "ACS COD Payouts",
        ]

    def test_no_active_carrier_drops_the_shipping_group(
        self, settings_values, carriers
    ):
        carriers.update(is_active=False)
        _tenant, previous = _bound()
        try:
            navigation = _sidebar(_superuser())
        finally:
            unbind_store_tenant(previous)

        assert "Shipping" not in {str(group["title"]) for group in navigation}


class TestRoles:
    @pytest.fixture
    def tenant(self, settings_values, carriers):
        tenant, previous = _bound()
        yield tenant
        unbind_store_tenant(previous)

    def test_staff_sees_its_tools_but_not_the_store_settings(self, tenant):
        entries = _entries(
            _sidebar(store_staff(tenant, role=TenantMembershipRole.STAFF))
        )

        assert "Orders" in entries
        assert "Emails" in entries
        for title in ("Store Settings", "Cache", "System", "Security & Access"):
            assert title not in entries, title

    def test_a_store_admin_may_purge_its_caches(self, tenant):
        entries = _entries(
            _sidebar(store_staff(tenant, role=TenantMembershipRole.ADMIN))
        )

        assert "Cache" in entries
        assert "Security & Access" not in entries

    def test_the_system_group_is_for_platform_superusers(self, tenant):
        navigation = _sidebar(_superuser())
        groups = {str(group["title"]): group for group in navigation}

        assert groups["System"]["collapsible"] is True
        assert "Stripe" in _entries([groups["System"]])

    def test_the_store_profile_opens_the_stores_own_row(self, tenant):
        entries = _entries(_sidebar(_superuser()))

        assert entries["Store Profile"]["link"].endswith(
            f"/tenant/tenant/{tenant.pk}/change/"
        )


def _pages(items) -> list[str]:
    """The page every entry opens, sub-menu entries in place of the menu."""
    pages: list[str] = []
    for item in items:
        if item.get("items"):
            pages += _pages(item["items"])
        else:
            pages.append(resolve(item["link"].split("?")[0]).url_name)
    return pages


#: What each role reached from the menu before its pages were folded away
#: (django#1416), with every feature on and with every switch off.
MENU_PAGES = json.loads((Path(__file__).parent / "menu_pages.json").read_text())


class TestFoldedAway:
    """Pages that are off or rare fold away in one group at the end; none of
    them becomes unreachable."""

    @pytest.fixture
    def tenant(self, settings_values, carriers):
        tenant, previous = _bound()
        yield tenant
        unbind_store_tenant(previous)

    @pytest.mark.parametrize("switches", ["on", "off"])
    @pytest.mark.parametrize("role", ["OWNER", "ADMIN", "STAFF"])
    def test_every_role_reaches_the_pages_it_reached_before(
        self, tenant, settings_values, switches, role
    ):
        if switches == "off":
            for name in list(settings_values):
                settings_values[name] = False

        menu = _sidebar(store_staff(tenant, role=TenantMembershipRole[role]))
        pages = [page for group in menu for page in _pages(group["items"])]

        assert set(MENU_PAGES[f"{switches}/{role}"]) - set(pages) == set()
        assert len(pages) == len(set(pages))

    def test_the_pages_of_every_day_come_first(self, tenant):
        first, *_rest = _sidebar(
            store_staff(tenant, role=TenantMembershipRole.STAFF)
        )

        assert first["title"] is None
        assert [str(item["title"]) for item in first["items"]] == [
            "Dashboard",
            "Orders",
            "Products",
            "Reviews",
            "Customers",
        ]

    def test_the_last_group_holds_what_is_rare_then_what_is_off(
        self, tenant, settings_values
    ):
        settings_values["LOYALTY_ENABLED"] = False
        settings_values["B2B_WHOLESALE_ENABLED"] = False

        *others, last = _sidebar(
            store_staff(tenant, role=TenantMembershipRole.OWNER)
        )

        assert str(last["title"]) == "Rarely used or off"
        assert last["collapsible"] is True
        assert [str(item["title"]) for item in last["items"]] == [
            "Manufacturers",
            "Attributes",
            "Images",
            "Tags",
            "Addresses",
            "Favourites",
            "Notifications",
            "Accepted legal texts",
            "Redirects",
            "Pickup Points",
            "VAT Rates",
            "Cache",
            "Wholesale",
            "Loyalty Tiers",
        ]
        assert not [
            item["title"]
            for group in others
            for item in group["items"]
            if item.get("badge") == "Off"
        ]

    def test_a_page_where_work_can_wait_is_never_folded(
        self, tenant, monkeypatch
    ):
        """Every page the dashboard sends somebody to, with something waiting
        behind each of its counts, and the failed publishes an alert opens."""
        monkeypatch.setattr(attention_rows, "_voucher_held_since", timezone.now)
        request = RequestFactory().get("/admin/")
        request.user = store_staff(tenant, role=TenantMembershipRole.OWNER)
        waiting = dict.fromkeys(navigation.attention_counts.get(), 1)

        rows = StoreAttention(request).shape(waiting)["rows"]
        opened = {resolve(urlsplit(row["href"]).path).url_name for row in rows}
        opened.add("builder_builderscheduledpublish_changelist")
        *_others, last = store_sidebar(request)

        assert {
            "order_returnreceipt_changelist",
            "shipping_acs_acsunrecognisedvoucher_changelist",
            "shipping_acs_acsvoucherhold_changelist",
        } <= opened
        assert opened & set(_pages(last["items"])) == set()


def test_badges_count_waiting_work(settings_values, carriers):
    OrderFactory.create_batch(2, num_order_items=0, status=OrderStatus.PENDING)
    entries = _entries(_sidebar(_superuser()))

    assert entries["Orders"]["badge"] == 2
    assert entries["Orders"]["badge_variant"] == "primary"
    assert entries["Carts"].get("badge") is None


def test_every_entry_has_a_link_unfold_will_render(settings_values, carriers):
    """Unfold drops an item without a ``link``, sub-menu parents too."""
    for group in _sidebar(_superuser()):
        for item in group["items"]:
            assert item["link"], item["title"]
            for child in item.get("items", []):
                assert child["link"], child["title"]


OPS = [{"icon": "router", "title": "RabbitMQ", "link": "http://mq.test/"}]


@override_settings(ADMIN_OPS_LINKS=OPS)
def test_the_site_menu_is_the_ops_consoles_for_platform_superusers():
    tenant = store_tenant("nav_ops")
    request = RequestFactory().get("/admin/")

    request.user = store_staff(tenant, role=TenantMembershipRole.OWNER)
    assert ops_site_dropdown(request) == []

    request.user = _superuser()
    assert ops_site_dropdown(request) == OPS


# Registered, and deliberately absent from the sidebar: rows edited inside
# their parent's form, and a token table nobody browses. Order items have
# a tab on every order page instead (``UNFOLD["TABS"]``). The email log and
# the suppression list are buttons on the Emails page.
REACHED_FROM_THEIR_PARENT = frozenset(
    {
        "emails.EmailLog",
        "emails.EmailSuppression",
        "cart.CartItem",
        "tag.TaggedItem",
        "socialaccount.SocialToken",
        "order.OrderItem",
    }
)


def test_every_store_page_is_reachable(settings_values, carriers):
    """A store model with an admin page is in the sidebar, in a tab
    strip, or named above with the reason it is not."""
    _tenant, previous = _bound()
    try:
        navigation = _sidebar(_superuser())
    finally:
        unbind_store_tenant(previous)

    links = [item["link"] for item in _entries(navigation).values()]
    links += [
        str(item["link"])
        for strip in get_config()["TABS"]
        for item in strip["items"]
    ]
    reached = {resolve(link.split("?")[0]).url_name for link in links}
    store_labels = store_app_labels()
    missing = sorted(
        model._meta.label
        for model in django_admin.site._registry
        if model._meta.app_label in store_labels
        and model._meta.label not in REACHED_FROM_THEIR_PARENT
        and not {
            f"{model._meta.app_label}_{model._meta.model_name}_changelist",
            f"{model._meta.app_label}_{model._meta.model_name}_change",
        }
        & reached
    )
    assert not missing, f"store pages no menu reaches: {missing}"


@override_settings(ROOT_URLCONF="tenant.urls_public")
def test_every_platform_page_is_in_the_platform_sidebar():
    def walk(items):
        for item in items:
            if "link" in item:
                yield str(item["link"])
            yield from walk(item.get("items", []))

    reached = {
        resolve(link).url_name
        for group in navigation.platform_sidebar(
            RequestFactory().get("/admin/")
        )
        for link in walk(group["items"])
    }
    missing = sorted(
        model._meta.label
        for model in platform_admin_site._registry
        if f"{model._meta.app_label}_{model._meta.model_name}_changelist"
        not in reached
    )
    assert not missing, f"platform pages the sidebar does not link: {missing}"
