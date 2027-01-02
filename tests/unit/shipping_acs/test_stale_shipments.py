"""Tests for the stale-shipment admin alert (``check_stale_acs_shipments``).

Background (prod 2026-07-11): non-terminal shipments poll forever with
no human signal — one parcel sat 3 days at the destination station
after a wrong-address delivery failure, another voucher stayed ``new``
for 50 days because the parcel was never handed over. The task emails
the store's operators (the ``ops.stale_shipments`` email type) a
digest and claims each row via ``stale_alert_sent`` (mirroring
``check_low_stock_products``); the poll service re-arms the flag when
tracking moves again.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone

from order.enum.status import PaymentStatus
from order.models.order import Order
from shipping_acs import client as acs_client
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment
from shipping_acs.services.tracking import AcsTracking
from shipping_acs.tasks.tracking import check_stale_acs_shipments
from tests.utils.orders import courier_cash_order

pytestmark = pytest.mark.django_db


def _stale_shipment(**overrides):
    """A NEW shipment with a voucher whose last event is 5 days old."""
    defaults = {
        "voucher_no": overrides.pop("voucher_no", "9700000001"),
        "shipment_state": AcsShipmentState.NEW,
        "last_event_at": timezone.now() - timedelta(days=5),
    }
    defaults.update(overrides)
    return AcsShipmentFactory(**defaults)


@pytest.fixture
def operators_configured(open_email_gates):
    mail.outbox.clear()
    with patch(
        "emails.recipients.store_operator_addresses",
        return_value=["admin@example.com"],
    ):
        yield


class TestCheckStaleAcsShipments:
    def test_alerts_and_claims_stale_shipment(self, operators_configured):
        shipment = _stale_shipment()

        mail.outbox.clear()
        result = check_stale_acs_shipments.run()

        assert result["alerted"] == 1
        assert result["ids"] == [shipment.id]
        assert len(mail.outbox) == 1
        shipment.refresh_from_db()
        assert shipment.stale_alert_sent is True

    def test_never_polled_shipment_uses_created_at_fallback(
        self, operators_configured
    ):
        shipment = _stale_shipment(last_event_at=None)
        AcsShipment.objects.filter(pk=shipment.pk).update(
            created_at=timezone.now() - timedelta(days=5)
        )

        mail.outbox.clear()
        result = check_stale_acs_shipments.run()

        assert result["alerted"] == 1
        assert len(mail.outbox) == 1

    def test_skips_fresh_terminal_pending_and_claimed(
        self, operators_configured
    ):
        # Fresh movement — not stale.
        _stale_shipment(
            voucher_no="9700000002",
            last_event_at=timezone.now() - timedelta(hours=6),
        )
        # Terminal — poller already skips it, alerting is noise.
        _stale_shipment(
            voucher_no="9700000003",
            shipment_state=AcsShipmentState.DELIVERED,
        )
        # No voucher yet — creation problems have their own path.
        AcsShipmentFactory(
            shipment_state=AcsShipmentState.PENDING_CREATION,
            last_event_at=timezone.now() - timedelta(days=5),
        )
        # Already alerted — claim flag dedupes.
        _stale_shipment(voucher_no="9700000004", stale_alert_sent=True)

        mail.outbox.clear()
        result = check_stale_acs_shipments.run()

        assert result == {"alerted": 0}
        assert mail.outbox == []

    def test_alerts_stranded_mint_after_24h(self, operators_configured):
        """A shipment stuck in ``pending_creation`` for over a day
        means the voucher mint failed permanently (prod order 143
        stranded 10 days) — it must appear in the digest even though
        it has no voucher."""
        # Cash on delivery: an unpaid online order in pending_creation is
        # not a stranded mint (it is waiting for its payment) and the
        # digest skips it.
        shipment = AcsShipmentFactory(
            order=courier_cash_order(),
            shipment_state=AcsShipmentState.PENDING_CREATION,
        )
        AcsShipment.objects.filter(pk=shipment.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )

        mail.outbox.clear()
        result = check_stale_acs_shipments.run()

        assert result["alerted"] == 1
        assert len(mail.outbox) == 1
        shipment.refresh_from_db()
        assert shipment.stale_alert_sent is True

    @pytest.mark.parametrize(
        "payment_status", [PaymentStatus.REFUNDED, PaymentStatus.PENDING]
    )
    def test_no_voucher_is_missing_for_an_order_that_ships_nothing(
        self, operators_configured, payment_status
    ):
        """The digest says to issue the voucher now, which is refused for an
        order whose payment went back. Its twin that is still to be paid in
        cash is named."""
        order = courier_cash_order()
        Order.objects.filter(pk=order.pk).update(payment_status=payment_status)
        shipment = AcsShipmentFactory(
            order=order, shipment_state=AcsShipmentState.PENDING_CREATION
        )
        AcsShipment.objects.filter(pk=shipment.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )

        named = {"alerted": 1, "ids": [shipment.id]}
        nobody = {"alerted": 0}
        assert check_stale_acs_shipments.run() == (
            nobody if payment_status == PaymentStatus.REFUNDED else named
        )

    def test_a_voucher_that_exists_is_followed_all_the_same(
        self, operators_configured
    ):
        """Its parcel may have left, whatever became of the payment."""
        order = courier_cash_order()
        Order.objects.filter(pk=order.pk).update(
            payment_status=PaymentStatus.REFUNDED
        )
        shipment = _stale_shipment(order=order)

        assert check_stale_acs_shipments.run()["ids"] == [shipment.id]

    def test_no_operators_releases_claim(self, open_email_gates):
        shipment = _stale_shipment()

        with patch(
            "emails.recipients.store_operator_addresses", return_value=[]
        ):
            mail.outbox.clear()
            result = check_stale_acs_shipments.run()

        assert result == {"alerted": 0, "reason": "skipped_no_recipient"}
        assert mail.outbox == []
        shipment.refresh_from_db()
        # Claim released so a future run (with recipients set) can alert.
        assert shipment.stale_alert_sent is False

    def test_email_failure_releases_claim(self, operators_configured):
        shipment = _stale_shipment()

        with patch(
            "emails.transport.deliver", side_effect=OSError("smtp down")
        ):
            mail.outbox.clear()
            result = check_stale_acs_shipments.run()

        assert result["alerted"] == 0
        assert "smtp down" in result["error"]
        shipment.refresh_from_db()
        assert shipment.stale_alert_sent is False


class TestStaleFlagRearm:
    def test_poll_clears_flag_when_new_event_arrives(self, monkeypatch):
        """A fresh tracking event re-arms the staleness alert."""
        event_time = timezone.now().replace(microsecond=0)

        class _MovingClient:
            billing_code = "TEST_BILLING"

            def tracking_summary(self, voucher_no):
                # shipment_status=1 keeps the state at NEW — no order
                # transition side-effects in this test.
                return {
                    "delivery_flag": 0,
                    "returned_flag": 0,
                    "shipment_status": 1,
                }

            def tracking_details(self, voucher_no):
                return [
                    {
                        "checkpoint_date_time": event_time.isoformat(),
                        "checkpoint_action": "ΠΑΡΑΛΑΒΗ",
                        "checkpoint_location": "ΑΘΗΝΑ",
                        "checkpoint_notes": "",
                    }
                ]

        monkeypatch.setattr(acs_client, "AcsClient", _MovingClient)

        shipment = _stale_shipment(stale_alert_sent=True)
        result = AcsTracking.poll_shipment_tracking(shipment)

        assert result.stale_alert_sent is False
