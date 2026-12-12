"""``agent.tasks.purge_expired_agent_changes``: the records of AI-app
changes are kept as long as the store's admin history,
``ADMIN_LOG_RETENTION_DAYS``, and ``0`` keeps them all."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from extra_settings.models import Setting

from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.tasks import purge_expired_agent_changes

pytestmark = pytest.mark.django_db

PERIOD_DAYS = 730


def _set_days(days: int) -> None:
    Setting.objects.update_or_create(
        name="ADMIN_LOG_RETENTION_DAYS",
        defaults={"value_type": Setting.TYPE_INT, "value_int": days},
    )


def _change(*, age_days: int) -> AgentChange:
    return AgentChange.objects.create(
        action="set_alert_level",
        tier=Tier.A,
        state=ChangeState.APPLIED,
        staff_id=1,
        agent_client="Test app",
        agent_client_id="client-1",
        target_type="product.Product",
        target_id="1",
        created_at=timezone.now() - timedelta(days=age_days),
    )


def test_deletes_only_changes_past_the_period():
    _set_days(PERIOD_DAYS)
    old = _change(age_days=PERIOD_DAYS + 1)
    recent = _change(age_days=PERIOD_DAYS - 1)

    result = purge_expired_agent_changes()

    assert result == {"deleted": 1}
    assert list(AgentChange.objects.values_list("pk", flat=True)) == [recent.pk]
    assert not AgentChange.objects.filter(pk=old.pk).exists()


def test_zero_keeps_every_change():
    _set_days(0)
    old = _change(age_days=5000)

    result = purge_expired_agent_changes()

    assert result == {"deleted": 0}
    assert AgentChange.objects.filter(pk=old.pk).exists()
