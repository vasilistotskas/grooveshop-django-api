"""``giftcard`` 0017 gives each dispute a purchase recorded a row of its own."""

from decimal import Decimal

import pytest

from tests.utils.migrations import migrate_to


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
        migrate_to(("giftcard", "0018_purchase_dispute_id_out_of_state"))
