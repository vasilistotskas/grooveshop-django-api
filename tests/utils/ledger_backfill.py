"""The payment ledger's rows of the orders from before it, written by the very
migration that gave them theirs (``order`` ``0067``)."""

from __future__ import annotations

import functools
import importlib
from decimal import Decimal

from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from order.models.order import Order

MIGRATION = "0067_backfill_payment_transactions"

backfill = importlib.import_module(f"order.migrations.{MIGRATION}")


@functools.cache
def historical_apps(migration: str = MIGRATION):
    """The model registry *migration* of ``order`` receives."""
    executor = MigrationExecutor(connection)
    return executor.loader.project_state(("order", migration)).apps


def add_paid_amount_columns() -> None:
    """Give ``order_order`` the columns 0067 reads.

    ``0071_order_drop_paid_amount_columns`` dropped them from the database
    the tests run on, but the backfill runs against the registry as of
    0067, whose ``Order`` still has ``paid_amount`` and its currency. The
    shape is the one 0070 left them in, nullable (the contract migration's
    ``reverse_sql``); the test transaction rolls the DDL back.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "ALTER TABLE order_order "
            "ADD COLUMN IF NOT EXISTS paid_amount numeric(11, 2) NULL, "
            "ADD COLUMN IF NOT EXISTS paid_amount_currency varchar(3) NULL"
        )


def paid_before_the_ledger(order: Order, amount: Decimal) -> None:
    """*order* was paid *amount* under the release that still called the
    column ``paid_amount``: the model no longer has it, so it is written
    through the registry 0067 receives."""
    historical_apps().get_model("order", "Order").objects.filter(
        pk=order.pk
    ).update(paid_amount=amount, paid_amount_currency="EUR")


def run_backfill() -> None:
    backfill.backfill_payment_transactions(historical_apps(), None)
