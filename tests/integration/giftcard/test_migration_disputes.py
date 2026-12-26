"""``giftcard`` 0017 gives each dispute a purchase recorded a row of its own,
and 0020 drops ``giftcard_purchase.dispute_id`` once 0018 has rolled out."""

import importlib
from decimal import Decimal

import pytest
from django.db import connection
from django.db.backends.base.introspection import FieldInfo

from tests.utils.migrations import migrate_to


def _purchase_columns() -> dict[str, FieldInfo]:
    with connection.cursor() as cursor:
        return {
            column.name: column
            for column in connection.introspection.get_table_description(
                cursor, "giftcard_purchase"
            )
        }


@pytest.mark.django_db
def test_a_recorded_dispute_gets_its_row():
    try:
        apps = migrate_to(
            ("giftcard", "0016_dispute_hold_and_refused_delivery")
        )
        purchases = apps.get_model("giftcard", "GiftCardPurchase")
        made = {
            name: purchases.objects.create(
                buyer_email="b@example.com",
                recipient_email="r@example.com",
                amount=Decimal(50),
                payment_id="pi_x",
                **fields,
            ).pk
            for name, fields in {
                "open": {"dispute_id": "dp_1", "dispute_status": "OPEN"},
                "lost by 0014": {"dispute_status": "LOST"},
                "viva, in another letter case": {
                    "provider_code": "viva_wallet",
                    "provider_transaction_id": "sale-ab",
                    "dispute_id": "SALE-AB",
                    "dispute_status": "OPEN",
                },
                "never disputed": {},
                "no standing known": {"dispute_id": "dp_2"},
            }.items()
        }
        apps = migrate_to(("giftcard", "0017_disputes_of_purchases"))
        rows = apps.get_model("giftcard", "GiftCardDispute").objects
        assert {
            name: list(
                rows.filter(purchase_id=pk).values_list(
                    "dispute_id", "status", "opened_at"
                )
            )
            for name, pk in made.items()
        } == {
            "open": [("dp_1", "OPEN", None)],
            "lost by 0014": [("pi_x", "LOST", None)],
            "viva, in another letter case": [("sale-ab", "OPEN", None)],
            "never disputed": [],
            "no standing known": [],
        }
    finally:
        migrate_to(("giftcard", "0020_purchase_drop_dispute_id_column"))


@pytest.mark.django_db
def test_contract_drops_dispute_id_column_and_reverses():
    migration = importlib.import_module(
        "giftcard.migrations.0020_purchase_drop_dispute_id_column"
    )
    assert migration.Migration.contract_of == [
        ("giftcard", "0018_purchase_dispute_id_out_of_state")
    ]

    try:
        migrate_to(("giftcard", "0020_purchase_drop_dispute_id_column"))
        assert "dispute_id" not in _purchase_columns()

        apps = migrate_to(("giftcard", "0019_expires_at_help_text"))
        columns = _purchase_columns()
        assert "dispute_id" in columns
        column = columns["dispute_id"]
        assert column.null_ok is False
        assert column.display_size == 255
        purchase = apps.get_model(
            "giftcard", "GiftCardPurchase"
        ).objects.create(
            buyer_email="b@example.com",
            recipient_email="r@example.com",
            amount=Decimal(50),
            payment_id="pi_x",
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT dispute_id FROM giftcard_purchase WHERE id = %s",
                [purchase.pk],
            )
            assert cursor.fetchone() == ("",)
            # The rows' deferred checks run before the table changes again.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

        # On a reused database the column was gone before the test began.
        migrate_to(("giftcard", "0020_purchase_drop_dispute_id_column"))
        assert "dispute_id" not in _purchase_columns()
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        migrate_to(("giftcard", "0020_purchase_drop_dispute_id_column"))
