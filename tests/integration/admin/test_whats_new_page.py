"""Admin What's New page, header badge, and platform control-plane variant."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from django.contrib import admin as django_admin
from django.db import connection
from django.test import Client, RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from rest_framework import status

from admin.platform_site import platform_admin_site
from releases.enum import Area, Audience, Environment, Kind
from releases.factories import WhatsNewEntryFactory
from tenant.auth_backends import (
    PLATFORM_IDENTITY_ATTR,
    PLATFORM_STAFF_BACKEND_PATH,
)
from tenant.enum import TenantMembershipRole
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory
from user.models import UserAccount

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant():
    tenant = store_tenant("whats_new_admin")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


def _staff_client(user) -> Client:
    client = Client()
    client.force_login(user, backend=PLATFORM_STAFF_BACKEND_PATH)
    return client


def _make_entry(
    *,
    entry_id: str,
    published_at: datetime,
    area: str = Area.SALES,
    kind: str = Kind.NEW,
    audience: str = Audience.STAFF,
    guide: str = "",
    en_title: str = "English title",
    en_body: str = "English body",
    el_title: str = "Ελληνικός τίτλος",
    el_body: str = "Ελληνικό κείμενο",
):
    entry = WhatsNewEntryFactory(
        environment=Environment.PRODUCTION,
        entry_id=entry_id,
        area=area,
        kind=kind,
        audience=audience,
        guide=guide,
        published_at=published_at,
    )
    entry.set_current_language("en")
    entry.title = en_title
    entry.body = en_body
    entry.save_translations()
    entry.set_current_language("el")
    entry.title = el_title
    entry.body = el_body
    entry.save_translations()
    return entry


class TestStoreWhatsNewPage:
    def test_unread_vs_changelog_and_grouping(self, tenant):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        user = store_staff(tenant, role=TenantMembershipRole.ADMIN)
        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=now - timedelta(days=2)
        )

        # Older than watermark: changelog only (November 2026)
        _make_entry(
            entry_id="backend/nov-entry",
            published_at=datetime(2026, 11, 15, 10, 0, tzinfo=UTC),
            area=Area.CATALOG,
            kind=Kind.FIXED,
            en_title="Old November fix",
            en_body="Fixed catalog export.",
        )
        # Newer than watermark: both tabs (December 2026), two areas
        _make_entry(
            entry_id="backend/dec-sales",
            published_at=now - timedelta(hours=3),
            area=Area.SALES,
            kind=Kind.NEW,
            en_title="New Sales feature",
            en_body="Track invoices faster.",
        )
        _make_entry(
            entry_id="backend/dec-shipping",
            published_at=now - timedelta(hours=1),
            area=Area.SHIPPING,
            kind=Kind.IMPROVED,
            en_title="Faster Shipping labels",
            en_body="Batch print labels.",
        )

        client = _staff_client(user)
        with translation.override("en"):
            resp_new = client.get(reverse("admin:whats-new"))
            resp_log = client.get(f"{reverse('admin:whats-new')}?tab=changelog")

        assert resp_new.status_code == status.HTTP_200_OK
        unread_groups = resp_new.context["unread_groups"]
        assert [g["label"] for g in unread_groups] == ["Sales", "Shipping"]
        assert [e.title for e in unread_groups[0]["entries"]] == [
            "New Sales feature"
        ]
        assert [e.title for e in unread_groups[1]["entries"]] == [
            "Faster Shipping labels"
        ]
        body_new = resp_new.content.decode()
        assert "New Sales feature" in body_new
        assert "Faster Shipping labels" in body_new
        assert "Old November fix" not in body_new

        assert resp_log.status_code == status.HTTP_200_OK
        changelog_groups = resp_log.context["changelog_groups"]
        assert [g["label"] for g in changelog_groups] == [
            "December 2026",
            "November 2026",
        ]
        assert [e.title for e in changelog_groups[0]["entries"]] == [
            "Faster Shipping labels",
            "New Sales feature",
        ]
        assert [e.title for e in changelog_groups[1]["entries"]] == [
            "Old November fix"
        ]

    def test_empty_states_for_both_tabs(self, tenant):
        user = store_staff(tenant, role=TenantMembershipRole.STAFF)
        client = _staff_client(user)

        with translation.override("en"):
            resp_new = client.get(reverse("admin:whats-new"))
            resp_log = client.get(f"{reverse('admin:whats-new')}?tab=changelog")

        assert resp_new.status_code == status.HTTP_200_OK
        assert resp_new.context["unread_groups"] == []
        assert "Nothing new since your last visit." in resp_new.content.decode()

        assert resp_log.status_code == status.HTTP_200_OK
        assert resp_log.context["changelog_groups"] == []
        assert (
            "No updates have been published yet." in resp_log.content.decode()
        )

    def test_guide_and_help_links_respect_docs_url_and_reader_language(
        self, tenant
    ):
        now = timezone.now()
        user = store_staff(tenant, role=TenantMembershipRole.STAFF)
        _make_entry(
            entry_id="backend/with-guide",
            published_at=now + timedelta(minutes=1),
            guide="/admin/sales/orders",
            en_title="Orders update",
            el_title="Ενημέρωση παραγγελιών",
        )
        client = _staff_client(user)

        # With DOCS_URL set, English uses unprefixed /admin/... paths.
        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=now - timedelta(minutes=5)
        )
        with (
            override_settings(DOCS_URL="https://docs.grooveshop.space"),
            translation.override("en"),
        ):
            resp_en = client.get(reverse("admin:whats-new"))
        html_en = resp_en.content.decode()
        assert (
            'href="https://docs.grooveshop.space/admin/sales/orders"' in html_en
        )
        assert resp_en.context["admin_footer"]["links"] == [
            {
                "title": "Help & Guides",
                "link": "https://docs.grooveshop.space/admin/",
            }
        ]
        assert 'href="https://docs.grooveshop.space/admin/"' in html_en

        # Greek adds the /el prefix; a trailing slash on DOCS_URL is stripped.
        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=now - timedelta(minutes=5)
        )
        with (
            override_settings(DOCS_URL="https://docs.grooveshop.space/"),
            translation.override("el"),
        ):
            resp_el = client.get(reverse("admin:whats-new"))
        html_el = resp_el.content.decode()
        assert (
            'href="https://docs.grooveshop.space/el/admin/sales/orders"'
            in html_el
        )
        help_links_el = resp_el.context["admin_footer"]["links"]
        assert len(help_links_el) == 1
        assert (
            help_links_el[0]["link"]
            == "https://docs.grooveshop.space/el/admin/"
        )
        assert 'href="https://docs.grooveshop.space/el/admin/"' in html_el

        # Empty DOCS_URL renders neither the guide link nor Help & Guides.
        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=now - timedelta(minutes=5)
        )
        with (
            override_settings(DOCS_URL=""),
            translation.override("en"),
        ):
            resp_empty = client.get(reverse("admin:whats-new"))
        assert "/admin/sales/orders" not in resp_empty.content.decode()
        assert resp_empty.context["admin_footer"]["links"] == []

    def test_opening_advances_only_callers_watermark(self, tenant):
        old_mark = timezone.now() - timedelta(days=5)
        caller = store_staff(tenant, role=TenantMembershipRole.STAFF)
        other = store_staff(tenant, role=TenantMembershipRole.STAFF)
        UserAccount.objects.filter(pk__in=[caller.pk, other.pk]).update(
            whats_new_seen_at=old_mark
        )
        _make_entry(
            entry_id="backend/fresh",
            published_at=timezone.now() - timedelta(hours=1),
            en_title="Fresh update",
        )

        client = _staff_client(caller)
        with translation.override("en"):
            first = client.get(reverse("admin:whats-new"))
            second = client.get(reverse("admin:whats-new"))

        caller.refresh_from_db()
        other.refresh_from_db()
        assert caller.whats_new_seen_at > old_mark
        assert other.whats_new_seen_at == old_mark
        # First visit still showed the unread item; second visit is empty.
        assert len(first.context["unread_groups"]) == 1
        assert second.context["unread_groups"] == []

    def test_watermark_advances_only_to_newest_shown_entry(self, tenant):
        now = timezone.now()
        old_mark = now - timedelta(hours=3)
        shown_at = now - timedelta(hours=1)
        later_at = now - timedelta(minutes=30)

        user = store_staff(tenant, role=TenantMembershipRole.STAFF)
        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=old_mark
        )
        _make_entry(
            entry_id="backend/shown-first",
            published_at=shown_at,
            en_title="Shown first",
        )

        client = _staff_client(user)
        with translation.override("en"):
            first = client.get(reverse("admin:whats-new"))

        assert [
            e.title
            for g in first.context["unread_groups"]
            for e in g["entries"]
        ] == ["Shown first"]
        user.refresh_from_db()
        assert user.whats_new_seen_at == shown_at

        # An entry published after the newest shown entry (even though earlier
        # than wall-clock now) stays unread until the next visit.
        _make_entry(
            entry_id="backend/arrived-between",
            published_at=later_at,
            en_title="Arrived between read and update",
        )
        with translation.override("en"):
            second = client.get(reverse("admin:whats-new"))

        assert [
            e.title
            for g in second.context["unread_groups"]
            for e in g["entries"]
        ] == ["Arrived between read and update"]
        user.refresh_from_db()
        assert user.whats_new_seen_at == later_at

        # Opening the page with nothing newer does not update the watermark.
        with (
            CaptureQueriesContext(connection) as queries,
            translation.override("en"),
        ):
            third = client.get(reverse("admin:whats-new"))

        assert third.context["unread_groups"] == []
        assert not any(
            "whats_new_seen_at" in q["sql"] and "UPDATE" in q["sql"]
            for q in queries.captured_queries
        )
        user.refresh_from_db()
        assert user.whats_new_seen_at == later_at

    def test_language_follows_reader_not_store_available_locales(self, tenant):
        # Store only serves Greek, but staff reads admin in English (and vice versa).
        tenant.available_locales = ["el"]
        tenant.save(update_fields=["available_locales"])

        now = timezone.now()
        user = store_staff(tenant, role=TenantMembershipRole.STAFF)
        _make_entry(
            entry_id="backend/bilingual",
            published_at=now - timedelta(minutes=1),
            en_title="English headline",
            en_body="English description.",
            el_title="Ελληνικός τίτλος είδησης",
            el_body="Ελληνική περιγραφή.",
        )

        client = _staff_client(user)
        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=now - timedelta(hours=1)
        )
        with translation.override("en"):
            resp_en = client.get(reverse("admin:whats-new"))
        html_en = resp_en.content.decode()
        assert "English headline" in html_en
        assert "English description." in html_en
        assert "Ελληνικός τίτλος είδησης" not in html_en

        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=now - timedelta(hours=1)
        )
        with translation.override("el"):
            resp_el = client.get(reverse("admin:whats-new"))
        html_el = resp_el.content.decode()
        assert "Ελληνικός τίτλος είδησης" in html_el
        assert "Ελληνική περιγραφή." in html_el
        assert "English headline" not in html_el

    def test_page_uses_visible_entries_role_gating(self, tenant):
        now = timezone.now()
        staff = store_staff(tenant, role=TenantMembershipRole.STAFF)
        UserAccount.objects.filter(pk=staff.pk).update(
            whats_new_seen_at=now - timedelta(hours=1)
        )
        _make_entry(
            entry_id="backend/staff-visible",
            published_at=now - timedelta(minutes=5),
            audience=Audience.STAFF,
            en_title="Staff visible item",
        )
        _make_entry(
            entry_id="backend/admin-only",
            published_at=now - timedelta(minutes=2),
            audience=Audience.ADMIN,
            en_title="Admin secret item",
        )

        client = _staff_client(staff)
        with translation.override("en"):
            resp = client.get(reverse("admin:whats-new"))
        html = resp.content.decode()
        assert "Staff visible item" in html
        assert "Admin secret item" not in html

    def test_anonymous_user_is_redirected_to_login(self, tenant):
        with translation.override("en"):
            resp = Client().get(reverse("admin:whats-new"))
        assert resp.status_code == status.HTTP_302_FOUND
        assert reverse("admin:login") in resp["Location"]


class TestWhatsNewHeader:
    def test_badge_shown_when_unread_and_hidden_at_zero(self, tenant):
        now = timezone.now()
        user = store_staff(tenant, role=TenantMembershipRole.STAFF)
        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=now - timedelta(hours=1)
        )
        _make_entry(
            entry_id="backend/unread-1",
            published_at=now - timedelta(minutes=10),
            audience=Audience.STAFF,
        )
        _make_entry(
            entry_id="backend/unread-2",
            published_at=now - timedelta(minutes=5),
            audience=Audience.STAFF,
        )
        # Admin-audience entry must NOT be counted for STAFF.
        _make_entry(
            entry_id="backend/unread-admin",
            published_at=now - timedelta(minutes=2),
            audience=Audience.ADMIN,
        )

        client = _staff_client(user)
        with translation.override("en"):
            resp_unread = client.get(reverse("admin:index"))
        assert resp_unread.context["whats_new_unread"] == 2
        assert reverse("admin:whats-new") in resp_unread.content.decode()
        assert "sidebar-badge" in resp_unread.content.decode()

        # Mark everything seen -> badge disappears.
        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=now + timedelta(minutes=5)
        )
        with translation.override("en"):
            resp_zero = client.get(reverse("admin:index"))
        assert resp_zero.context["whats_new_unread"] == 0
        assert reverse("admin:whats-new") in resp_zero.content.decode()

    def test_unread_count_skipped_on_popup_and_non_staff(self, tenant):
        user = store_staff(tenant, role=TenantMembershipRole.STAFF)
        setattr(user, PLATFORM_IDENTITY_ATTR, True)
        factory = RequestFactory()

        popup_request = factory.get("/admin/?_popup=1")
        popup_request.user = user
        popup_request.session = {
            "_auth_user_backend": PLATFORM_STAFF_BACKEND_PATH
        }

        with mock.patch("admin.whats_new.unread_count") as count_mock:
            ctx = django_admin.site.each_context(popup_request)
        count_mock.assert_not_called()
        assert ctx["whats_new_unread"] == 0
        assert ctx["whats_new_url"] == ""

        customer = UserAccountFactory(is_active=True, is_staff=False)
        anon_request = factory.get("/admin/")
        anon_request.user = customer
        with mock.patch("admin.whats_new.unread_count") as count_mock:
            ctx_non_staff = django_admin.site.each_context(anon_request)
        count_mock.assert_not_called()
        assert ctx_non_staff["whats_new_unread"] == 0
        assert ctx_non_staff["whats_new_url"] == ""

    def test_unread_count_adds_one_query_in_each_context(self, tenant):
        now = timezone.now()
        user = store_staff(tenant, role=TenantMembershipRole.STAFF)
        UserAccount.objects.filter(pk=user.pk).update(
            whats_new_seen_at=now - timedelta(hours=1)
        )
        user.refresh_from_db()
        setattr(user, PLATFORM_IDENTITY_ATTR, True)
        _make_entry(
            entry_id="backend/qcount",
            published_at=now - timedelta(minutes=5),
            audience=Audience.STAFF,
        )

        request = RequestFactory().get("/admin/")
        request.user = user
        request.session = {"_auth_user_backend": PLATFORM_STAFF_BACKEND_PATH}

        with CaptureQueriesContext(connection) as with_unread:
            ctx = django_admin.site.each_context(request)
        assert ctx["whats_new_unread"] == 1

        popup_request = RequestFactory().get("/admin/?_popup=1")
        popup_request.user = user
        popup_request.session = {
            "_auth_user_backend": PLATFORM_STAFF_BACKEND_PATH
        }
        with CaptureQueriesContext(connection) as without_unread:
            django_admin.site.each_context(popup_request)

        # Only the single COUNT(*) on releases_whatsnewentry is added.
        whats_new_queries = [
            q["sql"]
            for q in with_unread.captured_queries
            if "releases_whatsnewentry" in q["sql"]
        ]
        assert len(whats_new_queries) == 1
        assert not any(
            "releases_whatsnewentry" in q["sql"]
            for q in without_unread.captured_queries
        )


class TestPlatformWhatsNew:
    def test_platform_admin_shows_platform_entries_and_header_badge(
        self, bind_tenant
    ):
        bind_tenant(None, with_schema=True)
        now = timezone.now()
        superuser = UserAccountFactory(
            is_active=True, is_staff=True, is_superuser=True
        )
        UserAccount.objects.filter(pk=superuser.pk).update(
            whats_new_seen_at=now - timedelta(hours=1)
        )
        _make_entry(
            entry_id="backend/platform-only",
            published_at=now - timedelta(minutes=5),
            area=Area.PLATFORM,
            audience=Audience.PLATFORM,
            en_title="Platform control-plane update",
        )
        _make_entry(
            entry_id="backend/store-staff",
            published_at=now - timedelta(minutes=10),
            area=Area.SALES,
            audience=Audience.STAFF,
            en_title="Store sales update",
        )

        client = _staff_client(superuser)
        with (
            override_settings(ROOT_URLCONF="tenant.urls_public"),
            translation.override("en"),
        ):
            index_resp = client.get(reverse("platform_admin:index"))
            page_resp = client.get(reverse("platform_admin:whats-new"))

        assert index_resp.status_code == status.HTTP_200_OK
        assert index_resp.context["whats_new_unread"] == 2
        assert (
            reverse("platform_admin:whats-new", urlconf="tenant.urls_public")
            in index_resp.content.decode()
        )

        assert page_resp.status_code == status.HTTP_200_OK
        page_html = page_resp.content.decode()
        assert "Platform control-plane update" in page_html
        assert "Store sales update" in page_html
        # PlatformAdminSite is wired with the same mixin.
        assert platform_admin_site.name == "platform_admin"
