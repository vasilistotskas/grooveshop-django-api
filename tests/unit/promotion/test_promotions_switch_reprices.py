"""Switching promotions off or on re-prices the whole store at once.

The 03:00 price sweep was the only net under the switch, so for up to a
day product lists and search showed promotion prices the cart no longer
honoured, or the other way round. The switch now queues that sweep for
the store it moved on, once the change commits.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
from django.db import connection

from product.tasks import reevaluate_price_episodes
from promotion import offer_sync
from tests.utils.staff import store_tenant
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

DISPATCH = "tenant.switches.dispatch_on_commit"


def test_the_store_switch_reprices_its_store(bind_tenant_and_schema):
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))

    with patch(DISPATCH) as dispatch:
        switch_store_settings(PROMOTIONS_ENABLED=True)

    assert [
        c
        for c in dispatch.call_args_list
        if c.args[0] is reevaluate_price_episodes
    ] == [call(reevaluate_price_episodes, schema_name="shop_one")]


@pytest.fixture
def noted(monkeypatch) -> list[tuple[str, bool]]:
    """The stores whose offers were noted, and whether as they changed."""
    notes: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        offer_sync,
        "record_offer_periods",
        lambda *, as_it_changes: (
            notes.append((connection.schema_name, as_it_changes)) or set()
        ),
    )
    return notes


def test_the_store_switch_notes_the_moment(bind_tenant_and_schema, noted):
    """Not when a worker takes the run it queues."""
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))

    with patch(DISPATCH):
        switch_store_settings(PROMOTIONS_ENABLED=True)
        switch_store_settings(PROMOTIONS_ENABLED=True)
        switch_store_settings(LOYALTY_ENABLED=True)

    assert noted == [("shop_one", True)]


def test_the_plan_flag_notes_the_moment_in_its_store(noted):
    tenant = store_tenant("shop_two", promotions_enabled=False)

    with patch(DISPATCH):
        tenant.promotions_enabled = True
        tenant.save()
        tenant.name = "Renamed"
        tenant.save()

    assert noted == [("shop_two", True)]


def test_another_store_setting_reprices_nothing(bind_tenant_and_schema):
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))

    with patch(DISPATCH) as dispatch:
        switch_store_settings(LOYALTY_ENABLED=True)

    queued = [call.args[0] for call in dispatch.call_args_list]
    assert reevaluate_price_episodes not in queued


def test_the_platforms_own_setting_reprices_nothing():
    with patch(DISPATCH) as dispatch:
        switch_store_settings(PROMOTIONS_ENABLED=True)

    dispatch.assert_not_called()


def test_the_plan_flag_reprices_the_store_it_moved_on():
    tenant = store_tenant("shop_two", promotions_enabled=False)

    with patch(DISPATCH) as dispatch:
        tenant.promotions_enabled = True
        tenant.save()

    assert [
        c
        for c in dispatch.call_args_list
        if c.args[0] is reevaluate_price_episodes
    ] == [call(reevaluate_price_episodes, schema_name="shop_two")]


def test_a_tenant_save_that_leaves_the_flag_alone_reprices_nothing():
    tenant = store_tenant("shop_three", promotions_enabled=True)

    with patch(DISPATCH) as dispatch:
        tenant.name = "Renamed"
        tenant.save()

    dispatch.assert_not_called()


def test_saving_the_switch_unchanged_reprices_nothing(bind_tenant_and_schema):
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))

    # The first save is setup: its task would now run in ``shop_one``
    # (an eager task binds its dispatching schema), which has no row.
    with patch(DISPATCH):
        switch_store_settings(PROMOTIONS_ENABLED=True)

    with patch(DISPATCH) as dispatch:
        switch_store_settings(PROMOTIONS_ENABLED=True)

    dispatch.assert_not_called()


def test_a_partial_tenant_save_without_the_flag_reprices_nothing():
    tenant = store_tenant("shop_four", promotions_enabled=False)

    with patch(DISPATCH) as dispatch:
        tenant.promotions_enabled = True
        tenant.save(update_fields=["name"])

    dispatch.assert_not_called()
