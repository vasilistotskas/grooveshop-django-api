"""``CHECKOUT_ABANDONMENT_REMINDER_HOURS`` takes over from the single number,
and the reservation's flag leaves the code while its column stays (django#1082).
"""

from __future__ import annotations

import importlib

import pytest
from django.apps import apps as real_apps
from django.conf import settings
from django.db import connection
from django.utils import timezone
from extra_settings.models import Setting

from cart.checkout_reminder import HOURS_SETTING
from cart.setting_validators import validate_reminder_hours_setting
from order.models import StockReservation
from product.factories import ProductFactory
from tests.utils.migrations import migrate

pytestmark = pytest.mark.django_db

MIGRATION = "cart.migrations.0017_checkout_reminder_hours_setting"
OLD = "CHECKOUT_ABANDONMENT_HOURS"


class _SchemaEditor:
    class connection:
        alias = "default"


def _carry_over() -> None:
    importlib.import_module(MIGRATION).carry_over(real_apps, _SchemaEditor)


def test_the_declared_default_is_one_reminder_after_two_hours():
    declared = {e["name"]: e for e in settings.EXTRA_SETTINGS_DEFAULTS}
    assert OLD not in declared
    assert declared[HOURS_SETTING]["value"] == [2]


@pytest.mark.parametrize(
    ("old", "steps"), [(5, [5]), (0, [1]), (-3, [1]), (500, [168])]
)
def test_a_store_keeps_the_hours_it_had_set(old, steps):
    Setting.objects.filter(name=HOURS_SETTING).delete()
    Setting.objects.create(name=OLD, value_type=Setting.TYPE_INT, value_int=old)

    _carry_over()

    row = Setting.objects.get(name=HOURS_SETTING)
    assert row.value == steps
    assert validate_reminder_hours_setting(row.value)
    assert not Setting.objects.filter(name=OLD).exists()


def test_a_store_on_the_old_default_gets_the_new_one():
    Setting.objects.filter(name=HOURS_SETTING).delete()
    Setting.objects.create(name=OLD, value_type=Setting.TYPE_INT, value_int=2)

    _carry_over()

    assert not Setting.objects.filter(name__in=[OLD, HOURS_SETTING]).exists()


def _flag_default() -> str | None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'order_stockreservation' "
            "AND column_name = 'abandonment_notified'"
        )
        row = cursor.fetchone()
    assert row is not None, "the release still serving writes this column"
    return row[0]


def test_the_flags_column_stays_and_fills_itself():
    """Until the next release drops it: the serving release names it in
    every insert, the new one never does."""
    assert _flag_default() == "false"
    assert not hasattr(StockReservation, "abandonment_notified")

    migrate(("order", "0135_order_terms_version_backfill"))
    assert _flag_default() is None
    migrate(("order", "0136_abandonment_notified_out_of_state"))
    assert _flag_default() == "false"


def test_a_reservation_is_written_without_the_flag():
    reservation = StockReservation.objects.create(
        product=ProductFactory(num_images=0, num_reviews=0),
        quantity=1,
        session_id="x",
        expires_at=timezone.now(),
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT abandonment_notified FROM order_stockreservation "
            "WHERE id = %s",
            [reservation.pk],
        )
        assert cursor.fetchone() == (False,)
