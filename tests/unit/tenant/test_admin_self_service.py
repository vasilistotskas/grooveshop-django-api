"""Object-scoping for a store operator's own admin.

``TenantRolePermissionBackend`` decides that a store ADMIN/OWNER may
reach ``Tenant`` and ``UserTenantMembership`` at all; these tests cover
the other half — that they reach only THEIR row, their own team, and
only the fields that are theirs to set.

Without this layer ``change_tenant`` would be a licence to edit every
merchant's payment credentials, since a permission in Django is granted
per MODEL, not per object.
"""

from __future__ import annotations

from datetime import date

import pytest
from django.contrib.admin import site as admin_site
from django.db import connection
from django.test import RequestFactory
from django.utils import translation

from google_ads_dm import client as google_ads_dm_client
from tenant.auth_backends import PLATFORM_IDENTITY_ATTR
from tenant.enum import TenantMembershipRole
from tenant.models import Tenant, UserTenantMembership
from tenant.models.tenant_rules import GOOGLE_ADS_LABEL_FIELDS
from tenant.role_scopes import TENANT_SELF_EDITABLE_FIELDS
from tests.utils.admin_forms import form_data
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory
from user.models import UserAccount


@pytest.fixture
def tenant(db):
    return store_tenant("selfservice_tenant", store_name="Selfservice Store")


@pytest.fixture
def other_tenant(db):
    return store_tenant("selfservice_other")


def _request(user):
    request = RequestFactory().get("/admin/")
    request.user = user
    return request


def _store_operator(tenant, role=TenantMembershipRole.OWNER):
    user = UserAccountFactory(is_staff=True)
    setattr(user, PLATFORM_IDENTITY_ATTR, True)
    UserTenantMembership.objects.create(user=user, tenant=tenant, role=role)
    return user


def _superuser():
    user = UserAccountFactory(is_staff=True, is_superuser=True)
    setattr(user, PLATFORM_IDENTITY_ATTR, True)
    return user


@pytest.mark.django_db
class TestTenantAdminScoping:
    def _admin(self):
        return admin_site._registry[Tenant]

    def test_operator_sees_only_their_own_store(
        self, tenant, other_tenant, bind_tenant_and_schema
    ):
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        qs = self._admin().get_queryset(_request(user))
        assert list(qs.values_list("pk", flat=True)) == [tenant.pk]

    def test_superuser_sees_every_store(
        self, tenant, other_tenant, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(tenant)
        qs = self._admin().get_queryset(_request(_superuser()))
        pks = set(qs.values_list("pk", flat=True))
        assert {tenant.pk, other_tenant.pk} <= pks

    def test_platform_fields_are_read_only(
        self, tenant, bind_tenant_and_schema
    ):
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        readonly = set(self._admin().get_readonly_fields(_request(user)))
        for platform_field in (
            "schema_name",
            "slug",
            "plan",
            "paid_until",
            "is_active",
            "suspended_at",
            "allowed_csp_sources",
            "blog_enabled",
            "loyalty_enabled",
        ):
            assert platform_field in readonly, (
                f"{platform_field} is editable by a merchant"
            )

    def test_every_social_link_is_theirs_to_edit(
        self, tenant, bind_tenant_and_schema
    ):
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        readonly = set(self._admin().get_readonly_fields(_request(user)))
        socials = {
            field.name
            for field in Tenant._meta.fields
            if field.name.startswith("socials_")
        }
        assert "socials_linkedin" in socials
        assert socials.isdisjoint(readonly)

    def _profile(self, user, tenant):
        """The profile's tabs, as ``(title, fields)``."""
        with translation.override("en"):
            return [
                (str(title), options["fields"])
                for title, options in self._admin().get_fieldsets(
                    _request(user), tenant
                )
            ]

    @pytest.mark.parametrize(
        "role", [TenantMembershipRole.OWNER, TenantMembershipRole.ADMIN]
    )
    def test_the_profile_opens_on_identity_and_contact(
        self, tenant, bind_tenant_and_schema, role
    ):
        user = _store_operator(tenant, role)
        bind_tenant_and_schema(tenant)

        profile = self._profile(user, tenant)

        assert [title for title, _fields in profile] == [
            "Identity and contact",
            "Plan & Billing",
            "Marketing",
            "Email & Security",
            "Payments",
            "Shipping",
            "Invoicing & myDATA",
            "AI",
        ]
        assert profile[0][1][:4] == [
            "store_name",
            "store_description",
            "store_description_i18n",
            "contact_email",
        ]
        assert profile[1][1] == ["plan", "display_paid_until"]

    def test_a_store_is_shown_only_what_it_may_change(
        self, tenant, bind_tenant_and_schema, monkeypatch
    ):
        """Every field it may change, none of the platform's (its schema, its
        UUID, "protected", a platform secret), and the rows computed for
        it."""
        monkeypatch.setattr(
            google_ads_dm_client,
            "service_account_email",
            lambda: "ads@platform.example",
        )
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)

        shown = [
            f for _title, fields in self._profile(user, tenant) for f in fields
        ]

        assert sorted(shown) == sorted(
            {
                *TENANT_SELF_EDITABLE_FIELDS,
                "display_ai_month_tokens",
                "display_google_ads_service_account",
                "display_google_ads_linked",
                "display_from_email_in_use",
                "plan",
                "display_paid_until",
                "display_languages",
            }
        )

    def test_a_store_reads_its_term_and_languages_in_words(self):
        store = Tenant(
            default_locale="el",
            available_locales=["el", "en"],
            paid_until=date(2027, 3, 1),
        )
        bare = Tenant(default_locale="el", available_locales=[])

        with translation.override("en"):
            assert self._admin().display_languages(store) == "Greek, English"
            assert self._admin().display_languages(bare) == "Greek"
            assert self._admin().display_paid_until(store) == "03/01/2027"
            assert str(self._admin().display_paid_until(bare)) == "No end date"

    @pytest.mark.parametrize(
        ("served", "refused"),
        [(["el"], True), (["el", "en"], False), ([], False)],
    )
    def test_a_default_language_the_store_is_not_served_in_is_refused(
        self, bind_tenant_and_schema, served, refused
    ):
        """The model names ``available_locales``, which a store's own page
        has no field for: that was a server error."""
        tenant = store_tenant(
            "own_language", default_locale="el", available_locales=served
        )
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        form_class = self._admin().get_form(_request(user), tenant, change=True)
        data = form_data(form_class(instance=tenant))

        with translation.override("en"):
            form = form_class({**data, "default_locale": "en"}, instance=tenant)
            errors = form.errors

        assert errors == (
            {
                "default_locale": [
                    (
                        "Your store is not served in this language yet. Choose "
                        "one it is served in: Greek. The platform's team adds a "
                        "language."
                    )
                ]
            }
            if refused
            else {}
        )

    def test_the_platform_reads_what_the_cloudflare_fields_are_for(
        self, tenant, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(tenant)
        described = {}
        for name, user in (
            ("platform", _superuser()),
            ("store", _store_operator(tenant)),
        ):
            described[name] = [
                str(options["description"])
                for _title, options in self._admin().get_fieldsets(
                    _request(user), tenant
                )
                if "cloudflare_zone_id" in options["fields"]
                or "Cloudflare" in str(options.get("description", ""))
            ]

        assert len(described["platform"]) == 1
        assert described["store"] == []

    @pytest.mark.parametrize(
        ("address", "verified", "answer"),
        [
            ("orders@shop.example", True, True),
            ("orders@shop.example", False, False),
            ("", True, False),
        ],
    )
    def test_a_store_reads_whether_its_sender_address_is_in_use(
        self, address, verified, answer
    ):
        store = Tenant(from_email=address, from_email_verified=verified)

        assert self._admin().display_from_email_in_use(store) is answer

    @pytest.mark.parametrize(
        ("customer", "action", "answer"),
        [
            ("1234567890", "987", True),
            ("1234567890", "", False),
            ("", "987", False),
        ],
    )
    def test_a_store_reads_whether_the_platform_linked_its_google_ads(
        self, customer, action, answer
    ):
        store = Tenant(
            google_ads_customer_id=customer,
            google_ads_purchase_conversion_action_id=action,
        )

        assert self._admin().display_google_ads_linked(store) is answer

    def test_the_platform_operator_keeps_every_field(
        self, tenant, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(tenant)

        profile = self._profile(_superuser(), tenant)

        assert profile[0][0] == "Store"
        shown = {field for _title, fields in profile for field in fields}
        assert {
            "schema_name",
            "uuid",
            "is_protected",
            "acp_bearer_token",
            "cloudflare_api_token",
        } <= shown

    def test_the_active_flag_is_read_only_for_platform_operators_too(
        self, tenant, bind_tenant_and_schema
    ):
        """Suspend / Activate are the only way to change it: ticking it in
        the form skipped the media flush and left ``suspended_at`` behind,
        a store active by one rule and suspended by another."""
        bind_tenant_and_schema(tenant)
        readonly = set(
            self._admin().get_readonly_fields(_request(_superuser()))
        )
        assert "is_active" in readonly

    def test_their_own_settings_stay_editable(
        self, tenant, bind_tenant_and_schema
    ):
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        readonly = set(self._admin().get_readonly_fields(_request(user)))
        for own_field in (
            "store_name",
            "from_email",
            "ga_tracking_id",
            "google_ads_conversion_id",
            *GOOGLE_ADS_LABEL_FIELDS,
            "viva_wallet_client_id",
            "acs_api_key",
            "mydata_user_id",
            "mydata_subscription_key",
        ):
            assert own_field not in readonly, (
                f"{own_field} is their own to set but was read-only"
            )

    def test_the_change_form_saves_secrets_encrypted(
        self, tenant, bind_tenant_and_schema
    ):

        user = _superuser()
        bind_tenant_and_schema(None)
        form_class = self._admin().get_form(
            _request(user),
            tenant,
            fields=["stripe_secret_key", "mydata_subscription_key"],
        )
        form = form_class(
            {
                "stripe_secret_key": "sk_live_from_admin",
                "mydata_subscription_key": "mydata-from-admin",
            },
            instance=tenant,
        )
        assert form.is_valid(), form.errors
        form.save()

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT stripe_secret_key_encrypted, mydata_subscription_key "
                "FROM tenant_tenant WHERE id = %s",
                [tenant.pk],
            )
            stripe, mydata = cursor.fetchone()
        assert "sk_live_from_admin" not in stripe
        assert "mydata-from-admin" not in mydata
        tenant.refresh_from_db()
        assert tenant.stripe_secret_key == "sk_live_from_admin"
        assert tenant.mydata_subscription_key == "mydata-from-admin"

    def test_cannot_create_or_delete_stores(
        self, tenant, bind_tenant_and_schema
    ):
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        request = _request(user)
        assert self._admin().has_add_permission(request) is False
        assert self._admin().has_delete_permission(request) is False

    def test_domains_are_not_offered(self, tenant, bind_tenant_and_schema):
        """Domains steer routing and TLS — platform-controlled."""
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        assert self._admin().get_inlines(_request(user), None) == []

    def test_lifecycle_actions_are_withheld(
        self, tenant, bind_tenant_and_schema
    ):
        """A merchant must not be able to suspend or destroy their store."""
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        actions = self._admin().get_actions(_request(user))
        for name in (
            "suspend_tenants",
            "activate_tenants",
            "destroy_tenants",
            "delete_selected",
        ):
            assert name not in actions

    def test_superuser_keeps_lifecycle_actions(
        self, tenant, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(tenant)
        actions = self._admin().get_actions(_request(_superuser()))
        assert "suspend_tenants" in actions
        assert "destroy_tenants" in actions

    def test_module_is_reachable_on_a_tenant_host(
        self, tenant, bind_tenant_and_schema
    ):
        """Previously public-only, which made self-service impossible."""
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        assert self._admin().has_module_permission(_request(user)) is True

    def test_module_is_hidden_from_staff_role(
        self, tenant, bind_tenant_and_schema
    ):
        user = _store_operator(tenant, TenantMembershipRole.STAFF)
        bind_tenant_and_schema(tenant)
        assert not self._admin().has_module_permission(_request(user))


@pytest.mark.django_db
class TestMembershipAdminScoping:
    def _admin(self):
        return admin_site._registry[UserTenantMembership]

    def test_operator_sees_only_their_own_team(
        self, tenant, other_tenant, bind_tenant_and_schema
    ):
        user = _store_operator(tenant)
        stranger = UserAccountFactory(is_staff=True)
        UserTenantMembership.objects.create(
            user=stranger,
            tenant=other_tenant,
            role=TenantMembershipRole.OWNER,
        )
        bind_tenant_and_schema(tenant)
        qs = self._admin().get_queryset(_request(user))
        assert set(qs.values_list("tenant_id", flat=True)) == {tenant.pk}

    def test_admin_may_reach_the_team_page(
        self, tenant, bind_tenant_and_schema
    ):
        user = _store_operator(tenant, TenantMembershipRole.ADMIN)
        bind_tenant_and_schema(tenant)
        assert self._admin().has_module_permission(_request(user)) is True

    def test_staff_may_not_reach_the_team_page(
        self, tenant, bind_tenant_and_schema
    ):
        """ "cannot ... invite other staff" (TenantMembershipRole)."""
        user = _store_operator(tenant, TenantMembershipRole.STAFF)
        bind_tenant_and_schema(tenant)
        assert not self._admin().has_module_permission(_request(user))

    def test_an_admin_cannot_edit_the_owner(
        self, tenant, bind_tenant_and_schema
    ):
        """ "OWNER ... cannot be demoted/removed by other admins"."""
        admin_user = _store_operator(tenant, TenantMembershipRole.ADMIN)
        owner_row = UserTenantMembership.objects.create(
            user=UserAccountFactory(is_staff=True),
            tenant=tenant,
            role=TenantMembershipRole.OWNER,
        )
        bind_tenant_and_schema(tenant)
        request = _request(admin_user)
        assert not self._admin().has_change_permission(request, owner_row)
        assert not self._admin().has_delete_permission(request, owner_row)

    def test_an_owner_may_edit_an_owner(self, tenant, bind_tenant_and_schema):
        owner = _store_operator(tenant, TenantMembershipRole.OWNER)
        other_owner = UserTenantMembership.objects.create(
            user=UserAccountFactory(is_staff=True),
            tenant=tenant,
            role=TenantMembershipRole.OWNER,
        )
        bind_tenant_and_schema(tenant)
        assert self._admin().has_change_permission(_request(owner), other_owner)

    def test_an_admin_cannot_mint_an_owner(
        self, tenant, bind_tenant_and_schema
    ):
        """Otherwise ADMIN is indistinguishable from OWNER."""
        admin_user = _store_operator(tenant, TenantMembershipRole.ADMIN)
        bind_tenant_and_schema(tenant)
        field = UserTenantMembership._meta.get_field("role")
        formfield = self._admin().formfield_for_choice_field(
            field, _request(admin_user)
        )
        values = [value for value, _label in formfield.choices]
        assert TenantMembershipRole.OWNER not in values

    def test_cannot_grant_membership_in_another_store(
        self, tenant, other_tenant, bind_tenant_and_schema
    ):
        """The store is never a field: a posted one is ignored.

        Left as a field, an ADMIN could save a membership row pointing
        at another merchant and walk into that store's admin.
        """
        user = _store_operator(tenant, TenantMembershipRole.ADMIN)
        person = UserAccountFactory(email="grant.elsewhere@example.com")
        bind_tenant_and_schema(tenant)
        request = _request(user)

        form_class = self._admin().get_form(request, None)
        form = form_class(
            {
                "email": person.email,
                "role": TenantMembershipRole.STAFF,
                "tenant": other_tenant.pk,
            }
        )

        assert "tenant" not in form_class.base_fields
        assert form.is_valid(), form.errors
        assert form.instance.tenant == tenant

    def test_platform_console_keeps_every_store(
        self, tenant, other_tenant, bind_tenant_and_schema
    ):
        bind_tenant_and_schema(None)
        db_field = UserTenantMembership._meta.get_field("tenant")
        formfield = self._admin().formfield_for_foreignkey(
            db_field, _request(_superuser())
        )
        pks = set(formfield.queryset.values_list("pk", flat=True))
        assert {tenant.pk, other_tenant.pk} <= pks

    def test_an_owner_can_mint_an_owner(self, tenant, bind_tenant_and_schema):
        owner = _store_operator(tenant, TenantMembershipRole.OWNER)
        bind_tenant_and_schema(tenant)
        field = UserTenantMembership._meta.get_field("role")
        formfield = self._admin().formfield_for_choice_field(
            field, _request(owner)
        )
        values = [value for value, _label in formfield.choices]
        assert TenantMembershipRole.OWNER in values


@pytest.mark.django_db
class TestUserAdminPrivilegeFields:
    """``IsAdminUser`` is literally ``is_staff``.

    On a tenant host this admin edits that store's CUSTOMERS, so a store
    operator ticking ``is_staff`` would be granting API-admin rights.
    """

    def _admin(self):
        return admin_site._registry[UserAccount]

    def test_privilege_fields_are_read_only_for_non_superusers(
        self, tenant, bind_tenant_and_schema
    ):
        user = _store_operator(tenant)
        bind_tenant_and_schema(tenant)
        readonly = set(self._admin().get_readonly_fields(_request(user)))
        for field in ("is_staff", "is_superuser", "groups", "user_permissions"):
            assert field in readonly, f"{field} was editable by a merchant"

    def test_superuser_may_still_set_them(self, tenant, bind_tenant_and_schema):
        bind_tenant_and_schema(tenant)
        readonly = set(
            self._admin().get_readonly_fields(_request(_superuser()))
        )
        assert "is_staff" not in readonly
        assert "is_superuser" not in readonly
