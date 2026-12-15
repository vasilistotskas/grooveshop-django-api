"""What the daily sweep does for orders already erased.

``user.tasks.erase_late_carrier_data`` clears what a carrier writes about an
erased order after its erasure, the billing of an invoice that is no longer
owed, and the orders an earlier erasure left unfinished
(``order.privacy.finish_earlier_erasures``). The erasure itself is covered by
``test_gdpr_erasure_completeness.py``.
"""

from __future__ import annotations

from datetime import timedelta

from django.db import OperationalError
from django.utils import timezone

from order import privacy
from order.factories import OrderFactory
from order.inventory.stock import StockManager
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.stock_log import StockLog
from product.factories import ProductFactory
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import (
    AcsShipmentFactory,
    AcsTrackingEventFactory,
)
from shipping_acs.models import (
    AcsApiCall,
    AcsCodPayout,
    AcsShipment,
    AcsTrackingEvent,
)
from shipping_boxnow.factories import (
    BoxNowParcelEventFactory,
    BoxNowShipmentFactory,
)
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.models.parcel_event import BoxNowParcelEvent
from user.services.gdpr import anonymise_and_delete_user
from user.tasks import erase_late_carrier_data


def test_carrier_data_that_arrives_later_is_erased_by_the_sweep(subject):
    """A parcel still moving when its buyer is erased goes on being
    tracked, delivered and paid out. The daily sweep clears what a carrier
    writes about an erased order, however long ago the erasure was, the
    event that settles the parcel included; each kind of write finds its
    order on its own (no shipment row was touched). An order nothing was
    written about within ``ERASURE_CARRIER_SWEEP_LOOKBACK_DAYS`` is not
    read."""

    def acs_shipment(voucher, **metadata):
        return AcsShipmentFactory(
            order=OrderFactory(user=subject),
            voucher_no=voucher,
            shipment_state=AcsShipmentState.IN_TRANSIT,
            metadata=metadata,
        )

    checkpoint_acs = acs_shipment("7400000003")
    acs_shipment("7400000005")
    acs_shipment("7400000011", previous_vouchers=["7400000012"])
    quiet_acs = acs_shipment("7400000004")
    boxnow_order = OrderFactory(user=subject)
    boxnow = BoxNowShipmentFactory(order=boxnow_order)
    anonymise_and_delete_user(subject)

    # Erased 400 days ago, and nothing written about them since.
    long_ago = timezone.now() - timedelta(days=400)
    Order.objects.all_with_deleted().filter(user__isnull=True).update(
        personal_data_erased_at=long_ago
    )
    AcsShipment.objects.update(updated_at=long_ago)
    BoxNowShipment.objects.update(updated_at=long_ago)

    # Today: a checkpoint, a payout ACS reported by its voucher alone, a
    # poll of a voucher a re-mint replaced, and a BOX NOW webhook.
    settling = AcsTrackingEventFactory(
        shipment=checkpoint_acs,
        notes="Παρέλαβε η ίδια",
        raw_payload={"checkpoint_notes": "Παρέλαβε η ίδια"},
    )
    payout = AcsCodPayout.objects.create(
        voucher_no="7400000005",
        parcel_receiver="Ζ. Α.",
        raw_payload={"Parcel_Receiver": "Ζ. Α."},
    )
    call = AcsApiCall.objects.create(
        alias="ACS_Trackingsummary",
        duration_ms=1,
        outcome="ok",
        voucher_no="7400000012",
        response={"recipient": "Ζ. Α."},
    )
    webhook = BoxNowParcelEventFactory(
        shipment=boxnow,
        additional_information="Στο ντουλάπι 12",
        raw_payload={"data": {"customer": {"name": "Ζ. Α."}}},
    )
    # Written long ago, and not since: not read again.
    old = AcsTrackingEventFactory(shipment=quiet_acs, notes="Κάτι παλιό")
    AcsTrackingEvent.objects.filter(pk=old.pk).update(
        created_at=long_ago, updated_at=long_ago
    )

    erase_late_carrier_data()

    settling.refresh_from_db()
    assert settling.notes == ""
    assert settling.raw_payload == {}
    payout.refresh_from_db()
    assert payout.parcel_receiver == ""
    assert payout.raw_payload == {}
    assert not AcsApiCall.objects.filter(pk=call.pk).exists()
    webhook.refresh_from_db()
    assert webhook.additional_information == ""
    assert webhook.raw_payload == {"data": {}}
    assert AcsTrackingEvent.objects.get(pk=old.pk).notes == "Κάτι παλιό"
    assert BoxNowParcelEvent.objects.count() == 1


def test_a_canceled_owed_invoice_loses_its_billing_at_the_sweep(subject):
    """An INVOICE order erased while an invoice was owed keeps its
    counterparty; once the order is canceled no invoice is owed, and the
    next sweep clears it."""
    order = OrderFactory(
        user=subject,
        document_type="INVOICE",
        status="PENDING",
        billing_vat_id="998877665",
    )
    anonymise_and_delete_user(subject)
    order.refresh_from_db()
    assert order.billing_vat_id == "998877665"

    Order.objects.filter(pk=order.pk).update(status="CANCELED")
    erase_late_carrier_data()

    order.refresh_from_db()
    assert order.billing_vat_id == ""


def test_finishing_an_earlier_erasure_stamps_only_what_it_cleared(
    subject, monkeypatch
):
    """Each batch is one transaction with the stamp last: a batch that fails
    is rolled back (its carrier records and history stay as they were, to
    be cleared with it next time) and left unstamped, and the next batch
    still runs."""

    def old_way(voucher):
        order = OrderFactory(
            user=None, email=f"deleted-{voucher}@deleted.invalid"
        )
        event = AcsTrackingEventFactory(
            shipment=AcsShipmentFactory(order=order, voucher_no=voucher),
            notes="Παρέλαβε η αγοράστρια",
        )
        note = OrderHistory.log_note(order=order, note="sent to a@example.gr")
        return order, event, note

    failing, failing_event, failing_note = old_way("7400000020")
    later, later_event, _ = old_way("7400000021")

    stamp = privacy._clear_and_stamp

    def stamp_or_fail(order_ids):
        if failing.id in order_ids:
            raise OperationalError("canceling statement due to timeout")
        stamp(order_ids)

    monkeypatch.setattr(privacy, "_FINISH_BATCH", 1)
    monkeypatch.setattr(privacy, "_clear_and_stamp", stamp_or_fail)

    assert privacy.finish_earlier_erasures() == (1, 1)

    failing.refresh_from_db()
    failing_event.refresh_from_db()
    failing_note.refresh_from_db()
    assert failing.personal_data_erased_at is None
    assert failing_event.notes == "Παρέλαβε η αγοράστρια"
    assert "a@example.gr" in str(failing_note.new_value)
    later.refresh_from_db()
    later_event.refresh_from_db()
    assert later.personal_data_erased_at is not None
    assert later_event.notes == ""


def test_an_order_erased_the_old_way_is_finished_by_the_next_sweep(subject):
    """An order the earlier erasure left (the placeholder email, no stamp)
    loses what it kept at the next daily sweep: the browser identity and
    the cancel reason, the reason's copies, the email addresses in its
    history, and its carrier records, in the same run. A stamped order is
    not matched again."""
    reason = "Μετακομίζω στη Λάρισα οριστικά"
    order = OrderFactory(
        user=None,
        email="deleted-0123456789ab@deleted.invalid",
        first_name="[deleted]",
        metadata={
            "meta": {"client_ip_address": "203.0.113.9"},
            "cancellation": {"reason": reason, "previous_status": "PENDING"},
            "promotions": [{"code": "WELCOME"}],
        },
        billing_vat_id="998877665",
        document_type="RECEIPT",
    )
    note = OrderHistory.log_note(
        order=order,
        note="Order confirmation email sent to old.buyer@example.gr",
    )
    product = ProductFactory(stock=10)
    StockManager.decrement_stock(
        product_id=product.id,
        quantity=1,
        order_id=order.id,
        reason=f"Order {order.id} canceled: {reason}",
    )
    shipment = AcsShipmentFactory(order=order, voucher_no="7400000010")
    event = AcsTrackingEventFactory(
        shipment=shipment, notes="Παρέλαβε η αγοράστρια"
    )
    # Written long ago: only the finish step's own carrier erase reads them,
    # not the sweep of recent writes.
    long_ago = timezone.now() - timedelta(days=400)
    type(shipment).objects.filter(pk=shipment.pk).update(updated_at=long_ago)
    type(event).objects.filter(pk=event.pk).update(
        created_at=long_ago, updated_at=long_ago
    )
    done = OrderFactory(
        user=None,
        email="deleted-fffff@deleted.invalid",
        metadata={"kept": True, "meta": {"fbp": "fb.1.2.3"}},
    )
    Order.objects.filter(pk=done.pk).update(
        personal_data_erased_at=timezone.now()
    )

    result = erase_late_carrier_data()

    assert result["earlier_erasures_finished"] == 1
    order.refresh_from_db()
    assert "meta" not in order.metadata
    assert order.metadata["cancellation"] == {"previous_status": "PENDING"}
    assert order.metadata["promotions"] == [{"code": "WELCOME"}]
    assert order.personal_data_erased_at is not None
    assert order.billing_vat_id == ""
    note.refresh_from_db()
    assert "old.buyer@example.gr" not in str(note.new_value)
    assert not StockLog.objects.filter(
        order=order, reason__contains="Λάρισα"
    ).exists()
    event.refresh_from_db()
    assert event.notes == ""
    # An order already stamped is not matched again.
    done.refresh_from_db()
    assert done.metadata["kept"] is True
    assert done.metadata["meta"] == {"fbp": "fb.1.2.3"}
    assert erase_late_carrier_data()["earlier_erasures_finished"] == 0
