"""A store's AI usage record and the monthly budget the gateway enforces."""

from __future__ import annotations

from datetime import date
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.fields import DateTimeField

from tenant.ai_usage import budget, month_tokens, record_usage, resets_at
from tenant.enum import AIFeature
from tenant.models import AIUsage
from tests.utils.staff import store_tenant

SECRET = "gw-secret"
URL = "tenant:tenant-ai-usage"


def _renews() -> str:
    """This month's ``resetsAt`` as the API writes it."""
    return DateTimeField().to_representation(resets_at(timezone.localdate()))


def _report(client, **body):
    return client.post(
        reverse(URL),
        data={
            "schemaName": "ai_usage_store",
            "feature": "chat",
            "model": "gemini-3.5-flash-lite",
            "inputTokens": 100,
            "outputTokens": 20,
            **body,
        },
        content_type="application/json",
        HTTP_X_INTERNAL_TOKEN=SECRET,
    )


@pytest.mark.django_db
class TestRecordUsage:
    def test_reports_of_one_day_add_up_in_one_row(self):
        tenant = store_tenant("ai_usage_rows")
        for _ in range(2):
            record_usage(
                tenant,
                feature=AIFeature.CHAT,
                model="m",
                input_tokens=10,
                output_tokens=5,
            )
        row = AIUsage.objects.get(tenant=tenant)
        assert (row.input_tokens, row.output_tokens, row.requests) == (
            20,
            10,
            2,
        )

    def test_each_model_keeps_its_own_row(self):
        tenant = store_tenant("ai_usage_models")
        for model in ("a", "b"):
            record_usage(
                tenant,
                feature=AIFeature.CHAT,
                model=model,
                input_tokens=1,
                output_tokens=1,
            )
        assert AIUsage.objects.filter(tenant=tenant).count() == 2
        assert month_tokens(tenant) == 4

    def test_only_this_calendar_month_counts(self):
        tenant = store_tenant("ai_usage_month")
        for day in (date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 28)):
            AIUsage.objects.create(
                tenant=tenant,
                day=day,
                feature=AIFeature.CHAT,
                model="m",
                input_tokens=100,
                output_tokens=0,
                requests=1,
            )
        assert month_tokens(tenant, date(2026, 11, 28)) == 200


@pytest.mark.django_db
class TestBudget:
    def test_no_budget_is_never_exhausted(self):
        tenant = store_tenant("ai_budget_none")
        record_usage(
            tenant,
            feature=AIFeature.CHAT,
            model="m",
            input_tokens=10**9,
            output_tokens=0,
        )
        answer = budget(tenant)
        assert answer.monthly_token_budget is None
        assert answer.exhausted is False

    def test_reaching_the_budget_exhausts_it(self):
        tenant = store_tenant("ai_budget_cap", ai_monthly_token_budget=150)
        below = record_usage(
            tenant,
            feature=AIFeature.CHAT,
            model="m",
            input_tokens=100,
            output_tokens=49,
        )
        assert (below.month_tokens, below.exhausted) == (149, False)
        reached = record_usage(
            tenant,
            feature=AIFeature.CHAT,
            model="m",
            input_tokens=1,
            output_tokens=0,
        )
        assert (reached.month_tokens, reached.exhausted) == (150, True)

    def test_a_zero_budget_is_refused(self):
        tenant = store_tenant("ai_budget_zero")
        tenant.ai_monthly_token_budget = 0
        with pytest.raises(ValidationError) as exc:
            tenant.full_clean()
        assert "ai_monthly_token_budget" in exc.value.message_dict


class TestResetsAt:
    """The budget renews at midnight of the next month's first day, in
    the platform's time zone, whatever its offset is that day."""

    @pytest.mark.parametrize(
        ("today", "renews"),
        [
            (date(2026, 11, 29), "2026-12-01T00:00:00+02:00"),
            (date(2026, 12, 31), "2027-01-01T00:00:00+02:00"),
            (date(2027, 3, 1), "2027-04-01T00:00:00+03:00"),
            (date(2028, 2, 29), "2028-03-01T00:00:00+02:00"),
        ],
    )
    def test_the_next_months_first_midnight(self, settings, today, renews):
        settings.TIME_ZONE = "Europe/Athens"
        with timezone.override(ZoneInfo("Europe/Athens")):
            assert resets_at(today).isoformat() == renews

    @pytest.mark.django_db
    def test_the_budget_answer_carries_it(self):
        today = date(2026, 11, 29)
        tenant = store_tenant("ai_usage_store")
        assert budget(tenant, today).resets_at == resets_at(today)


@pytest.mark.django_db
class TestAIUsageEndpoint:
    @pytest.fixture(autouse=True)
    def _secret(self, settings):
        settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET

    def test_post_records_the_turn_and_answers_the_month(self):
        tenant = store_tenant("ai_usage_store", ai_monthly_token_budget=1000)
        response = _report(Client())
        assert response.status_code == status.HTTP_200_OK
        assert response["Cache-Control"] == "private, no-store"
        assert response.json() == {
            "monthTokens": 120,
            "monthlyTokenBudget": 1000,
            "exhausted": False,
            "resetsAt": _renews(),
        }
        row = AIUsage.objects.get(tenant=tenant)
        assert (row.feature, row.model) == ("chat", "gemini-3.5-flash-lite")

    def test_the_editors_assistant_is_recorded_apart(self):
        store_tenant("ai_usage_store", ai_monthly_token_budget=1000)
        _report(Client())

        response = _report(Client(), feature="builder", outputTokens=30)

        assert response.json()["monthTokens"] == 250
        assert sorted(AIUsage.objects.values_list("feature", flat=True)) == [
            "builder",
            "chat",
        ]

    def test_get_answers_without_recording(self):
        store_tenant("ai_usage_store", ai_monthly_token_budget=100)
        _report(Client(), inputTokens=100, outputTokens=0)
        response = Client().get(
            reverse(URL),
            {"schemaName": "ai_usage_store"},
            HTTP_X_INTERNAL_TOKEN=SECRET,
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "monthTokens": 100,
            "monthlyTokenBudget": 100,
            "exhausted": True,
            "resetsAt": _renews(),
        }
        assert AIUsage.objects.get().requests == 1

    @pytest.mark.parametrize("token", ["", "wrong"])
    def test_any_other_caller_gets_404(self, token):
        store_tenant("ai_usage_store")
        client = Client()
        assert (
            client.get(
                reverse(URL),
                {"schemaName": "ai_usage_store"},
                HTTP_X_INTERNAL_TOKEN=token,
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )
        response = client.post(
            reverse(URL),
            data={"schemaName": "ai_usage_store"},
            content_type="application/json",
            HTTP_X_INTERNAL_TOKEN=token,
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not AIUsage.objects.exists()

    def test_unknown_and_inactive_stores_get_404(self):
        store_tenant("ai_usage_store", is_active=False)
        assert _report(Client()).status_code == status.HTTP_404_NOT_FOUND
        assert (
            _report(Client(), schemaName="no_such_store").status_code
            == status.HTTP_404_NOT_FOUND
        )

    @pytest.mark.parametrize(
        "body",
        [
            {"feature": "newsletter"},
            {"inputTokens": -1},
            {"outputTokens": 10**9 + 1},
            {"model": ""},
        ],
    )
    def test_a_malformed_report_is_refused(self, body):
        store_tenant("ai_usage_store")
        assert _report(Client(), **body).status_code == (
            status.HTTP_400_BAD_REQUEST
        )
        assert not AIUsage.objects.exists()

    def test_a_report_does_not_touch_the_tenant_row(self):
        tenant = store_tenant("ai_usage_store")
        with patch("tenant.models.Tenant.save") as save:
            _report(Client())
        save.assert_not_called()
        tenant.refresh_from_db()
