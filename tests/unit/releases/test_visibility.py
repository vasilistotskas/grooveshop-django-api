"""Visibility predicate and unread counter for What's New entries."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings
from django.utils import timezone
from extra_settings.models import Setting

from releases.enum import Audience, Environment
from releases.factories import WhatsNewEntryFactory
from releases.visibility import unread_count, visible_entries
from tenant.auth_backends import PLATFORM_IDENTITY_ATTR
from tenant.enum import TenantMembershipRole
from tenant.models import UserTenantMembership
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory


def _request_for(user):
    request = RequestFactory().get("/admin/")
    request.user = user
    return request


def _stamp_platform_identity(user):
    setattr(user, PLATFORM_IDENTITY_ATTR, True)
    return user


def _make_store_member(tenant, role: str):
    user = UserAccountFactory(is_active=True, is_staff=True, is_superuser=False)
    UserTenantMembership.objects.create(
        user=user, tenant=tenant, role=role, is_active=True
    )
    return _stamp_platform_identity(user)


def _set_setting(name: str, value: bool) -> None:
    Setting.objects.update_or_create(
        name=name,
        defaults={
            "value_type": Setting.TYPE_BOOL,
            "value_bool": value,
        },
    )


@pytest.mark.django_db
class TestVisibilityRoles:
    def test_role_hierarchy_on_store_host(self, bind_tenant):
        tenant = store_tenant("releases_roles")
        staff_entry = WhatsNewEntryFactory(
            entry_id="backend/staff-item", audience=Audience.STAFF
        )
        admin_entry = WhatsNewEntryFactory(
            entry_id="backend/admin-item", audience=Audience.ADMIN
        )
        owner_entry = WhatsNewEntryFactory(
            entry_id="backend/owner-item", audience=Audience.OWNER
        )
        WhatsNewEntryFactory(
            entry_id="backend/platform-item", audience=Audience.PLATFORM
        )

        staff_user = _make_store_member(tenant, TenantMembershipRole.STAFF)
        admin_user = _make_store_member(tenant, TenantMembershipRole.ADMIN)
        owner_user = _make_store_member(tenant, TenantMembershipRole.OWNER)

        bind_tenant(tenant)
        assert list(visible_entries(_request_for(staff_user))) == [staff_entry]
        assert set(visible_entries(_request_for(admin_user))) == {
            staff_entry,
            admin_entry,
        }
        assert set(visible_entries(_request_for(owner_user))) == {
            staff_entry,
            admin_entry,
            owner_entry,
        }

    def test_platform_audience_only_visible_in_control_plane(self, bind_tenant):
        tenant = store_tenant("releases_platform")
        staff_entry = WhatsNewEntryFactory(
            entry_id="backend/store-item", audience=Audience.STAFF
        )
        platform_entry = WhatsNewEntryFactory(
            entry_id="backend/control-plane-item", audience=Audience.PLATFORM
        )
        superuser = _stamp_platform_identity(
            UserAccountFactory(is_active=True, is_staff=True, is_superuser=True)
        )

        # On a store host, even a platform superuser does not see platform entries.
        bind_tenant(tenant)
        assert list(visible_entries(_request_for(superuser))) == [staff_entry]

        # On the control plane (public schema, no tenant bound), superuser sees both.
        bind_tenant(None, with_schema=True)
        assert set(visible_entries(_request_for(superuser))) == {
            staff_entry,
            platform_entry,
        }

    def test_anonymous_and_non_staff_customer_see_nothing(self, bind_tenant):
        tenant = store_tenant("releases_anon")
        WhatsNewEntryFactory(entry_id="backend/public-news")
        customer = UserAccountFactory(
            is_active=True, is_staff=True, is_superuser=False
        )

        bind_tenant(tenant)
        assert list(visible_entries(_request_for(AnonymousUser()))) == []
        assert list(visible_entries(_request_for(customer))) == []


@pytest.mark.django_db
class TestVisibilityFeaturesAndState:
    def test_feature_live_setting_off_and_unavailable(self, bind_tenant):
        tenant = store_tenant(
            "releases_features",
            promotions_enabled=True,
            loyalty_enabled=False,
        )
        # Promotions: plan ON, setting OFF -> SETTING_OFF
        _set_setting("PROMOTIONS_ENABLED", False)
        # Newsletter: no plan flag, setting ON -> LIVE
        _set_setting("NEWSLETTER_ENABLED", True)
        # Loyalty: plan OFF -> UNAVAILABLE
        _set_setting("LOYALTY_ENABLED", True)
        _set_setting("CUSTOMER_ACCOUNTS_ENABLED", True)

        global_entry = WhatsNewEntryFactory(
            entry_id="backend/global", feature=""
        )
        live_entry = WhatsNewEntryFactory(
            entry_id="backend/newsletter", feature="newsletter"
        )
        setting_off_entry = WhatsNewEntryFactory(
            entry_id="backend/promotions", feature="promotions"
        )
        WhatsNewEntryFactory(entry_id="backend/loyalty", feature="loyalty")

        staff_user = _make_store_member(tenant, TenantMembershipRole.STAFF)
        admin_user = _make_store_member(tenant, TenantMembershipRole.ADMIN)

        bind_tenant(tenant)
        # STAFF cannot configure settings: sees global + LIVE only.
        assert set(visible_entries(_request_for(staff_user))) == {
            global_entry,
            live_entry,
        }
        # ADMIN holds CONFIGURE_PERMISSION: sees global + LIVE + SETTING_OFF,
        # still NOT UNAVAILABLE (off plan).
        assert set(visible_entries(_request_for(admin_user))) == {
            global_entry,
            live_entry,
            setting_off_entry,
        }

    def test_withdrawn_and_other_environment_entries_are_hidden(
        self, bind_tenant
    ):
        tenant = store_tenant("releases_state")
        live_prod = WhatsNewEntryFactory(
            entry_id="backend/live-prod",
            environment=Environment.PRODUCTION,
            withdrawn_at=None,
        )
        WhatsNewEntryFactory(
            entry_id="backend/withdrawn-prod",
            environment=Environment.PRODUCTION,
            withdrawn_at=timezone.now(),
        )
        live_staging = WhatsNewEntryFactory(
            entry_id="backend/live-staging",
            environment=Environment.STAGING,
            withdrawn_at=None,
        )
        staff_user = _make_store_member(tenant, TenantMembershipRole.STAFF)

        bind_tenant(tenant)
        with override_settings(SYSTEM_ENV="production"):
            assert list(visible_entries(_request_for(staff_user))) == [
                live_prod
            ]
        with override_settings(SYSTEM_ENV="staging"):
            assert list(visible_entries(_request_for(staff_user))) == [
                live_staging
            ]


@pytest.mark.django_db
class TestUnreadCount:
    def test_counts_only_visible_entries_newer_than_seen_at(self, bind_tenant):
        tenant = store_tenant("releases_unread")
        now = timezone.now()
        staff_user = _make_store_member(tenant, TenantMembershipRole.STAFF)
        staff_user.whats_new_seen_at = now
        staff_user.save(update_fields=["whats_new_seen_at"])

        # Older than watermark -> read
        WhatsNewEntryFactory(
            entry_id="backend/old",
            audience=Audience.STAFF,
            published_at=now - timedelta(hours=1),
        )
        # Exactly at watermark -> read
        WhatsNewEntryFactory(
            entry_id="backend/exact",
            audience=Audience.STAFF,
            published_at=now,
        )
        # Newer & visible -> unread (1)
        WhatsNewEntryFactory(
            entry_id="backend/new-1",
            audience=Audience.STAFF,
            published_at=now + timedelta(minutes=1),
        )
        # Newer & visible -> unread (2)
        WhatsNewEntryFactory(
            entry_id="backend/new-2",
            audience=Audience.STAFF,
            published_at=now + timedelta(minutes=2),
        )
        # Newer but higher role -> not counted
        WhatsNewEntryFactory(
            entry_id="backend/new-owner",
            audience=Audience.OWNER,
            published_at=now + timedelta(minutes=3),
        )
        # Newer but withdrawn -> not counted
        WhatsNewEntryFactory(
            entry_id="backend/new-withdrawn",
            audience=Audience.STAFF,
            published_at=now + timedelta(minutes=4),
            withdrawn_at=now + timedelta(minutes=5),
        )

        bind_tenant(tenant)
        assert unread_count(_request_for(staff_user)) == 2
        assert unread_count(_request_for(AnonymousUser())) == 0
