"""What the editor's AI assistant can do in this store, as a person sees it."""

from __future__ import annotations

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.fields import DateTimeField
from rest_framework.test import APIClient

from tenant.ai_usage import record_usage, resets_at
from tenant.enum import AIFeature, AIProvider, TenantMembershipRole
from tests.integration.builder.conftest import api_as
from tests.utils.openapi import assert_matches_response
from tests.utils.staff import store_staff

pytestmark = pytest.mark.django_db

URL = "builder:assistant"


def ask(person):
    return api_as(person).get(reverse(URL))


@pytest.fixture
def ai_profile(tenant):
    tenant.ai_provider = AIProvider.OPENROUTER
    tenant.ai_model = "anthropic/claude-sonnet-4:beta"
    tenant.ai_api_key = "sk-or-v1-secret-token"
    tenant.save()
    return tenant


class TestWhetherItRuns:
    def test_a_store_with_an_ai_profile_has_it(
        self, ai_profile, admin, openapi_schema
    ):
        response = ask(admin)

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["available"] is True
        assert body["budget"]["exhausted"] is False
        assert_matches_response(
            openapi_schema, "/api/v1/builder/assistant", body
        )

    def test_a_store_without_one_does_not(self, tenant, admin):
        assert ask(admin).json()["available"] is False

    def test_it_never_names_the_key(self, ai_profile, admin):
        assert "sk-or-v1" not in ask(admin).content.decode()

    def test_a_shopper_and_a_visitor_may_not(self, ai_profile):
        from user.factories.account import UserAccountFactory

        shopper = api_as(UserAccountFactory()).get(reverse(URL))
        visitor = APIClient().get(reverse(URL))

        assert shopper.status_code == status.HTTP_403_FORBIDDEN
        assert visitor.status_code == status.HTTP_401_UNAUTHORIZED
        assert "settingsUrl" not in shopper.content.decode()


class TestWhoIsSentToTheSettings:
    @pytest.mark.parametrize(
        "role", [TenantMembershipRole.OWNER, TenantMembershipRole.ADMIN]
    )
    def test_a_person_who_may_change_them_gets_the_page(self, tenant, role):
        person = store_staff(tenant, role=role)

        url = ask(person).json()["settingsUrl"]

        assert url.endswith(
            reverse("admin:tenant_tenant_change", args=[tenant.pk])
        )

    def test_everyone_else_gets_none(self, tenant, staff):
        response = ask(staff)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["settingsUrl"] is None


class TestTheBudget:
    def test_a_used_up_month_says_when_it_renews(self, ai_profile, admin):
        ai_profile.ai_monthly_token_budget = 100
        ai_profile.save()
        record_usage(
            ai_profile,
            feature=AIFeature.BUILDER,
            model="anthropic/claude-sonnet-4:beta",
            input_tokens=90,
            output_tokens=10,
        )

        budget = ask(admin).json()["budget"]

        assert budget["exhausted"] is True
        assert budget["resetsAt"] == DateTimeField().to_representation(
            resets_at(timezone.localdate())
        )
