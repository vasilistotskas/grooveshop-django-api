"""A courier or locker sale's receipt (#747): issued with movement indication
when its voucher or parcel is recorded, and never holding the parcel.

Owner decisions (2026-11-18): only a store whose receipts the platform issues
(``MyDataConfig.is_ready``), and that has set its dispatch point, changes at
all; shipping never waits for myDATA. A receipt AADE does not answer for is
issued under its loss-of-connection procedure (``transmissionFailure`` 3)
and sent again by a sweep; a refusal is the store's data problem and is
reported. An order canceled before its parcel left has its unused receipt
canceled in myDATA, not credited.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import override

from order.accounting.movement import (
    ReceiptMovement,
    receipt_movement,
)
from order.accounting.mydata.types import (
    ERROR_DUPLICATE_UID,
)
from order.accounting.receipt_render import (
    build_context,
)
from order.accounting.receipt_rules import (
    receipt_issuable,
)
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle.service import OrderLifecycleService
from order.lifecycle.tracking import add_tracking_info
from order.models.invoice import Invoice, MyDataStatus
from order.tasks.receipts import (
    generate_order_invoice,
    issue_receipt_for_pickup,
)
from shipping.enum import ShippingKind
from shipping_acs.factories import AcsStationFactory
from shipping_acs.models import AcsShipment
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_boxnow.factories import BoxNowLockerFactory, BoxNowShipmentFactory
from tests.utils.mydata import (
    FakeAade,
    mydata_enabled,
)
from tests.utils.receipt_movement import (
    acs_order,
    deferred_on_commit,
    emailed,
    issue_receipt_of,
    order_notes,
    paid_order,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("no_weasyprint"),
]


class TestWhenTheReceiptIsIssuable:
    @pytest.mark.usefixtures("dispatch_point")
    def test_a_carrier_order_before_it_ships(self):
        assert receipt_issuable(acs_order())

    def test_not_before_the_store_sets_its_dispatch_point(self):
        """It keeps today's receipt at SHIPPED instead."""
        assert not receipt_issuable(acs_order())

    @pytest.mark.usefixtures("dispatch_point")
    def test_not_before_the_carrier_holds_its_voucher(self):
        """ACS's shipment row is written at checkout, before the voucher is
        asked for: a row alone is no parcel the carrier accepted."""
        assert not receipt_issuable(acs_order(voucher=False))

    @pytest.mark.usefixtures("dispatch_point")
    def test_not_on_a_tracking_number_typed_without_a_voucher(self):
        """Staff can type a tracking number on the order; ACS holds no
        voucher for it, so no parcel has been handed to a carrier."""
        order = acs_order(voucher=False)
        type(order).objects.filter(pk=order.pk).update(
            tracking_number="9810000001", shipping_carrier="acs"
        )
        order.refresh_from_db()

        assert not receipt_issuable(order)

    @pytest.mark.usefixtures("dispatch_point")
    def test_a_locker_order_once_box_now_holds_its_parcel(self):
        order = paid_order("boxnow")
        shipment = BoxNowShipmentFactory(order=order)
        assert not receipt_issuable(order)

        type(shipment).objects.filter(pk=shipment.pk).update(
            parcel_id="9200000747"
        )
        order = type(order).objects.get(pk=order.pk)

        assert receipt_issuable(order)

    @pytest.mark.usefixtures("dispatch_point")
    def test_not_one_the_merchant_delivers(self):
        assert not receipt_issuable(paid_order("flat_rate"))

    @pytest.mark.usefixtures("dispatch_point")
    def test_not_one_still_owed_online(self):
        order = acs_order()
        type(order).objects.filter(pk=order.pk).update(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        order.refresh_from_db()

        assert not receipt_issuable(order)


@pytest.mark.usefixtures("dispatch_point")
class TestTheReceiptCarriesTheMovement:
    def test_a_home_delivery_goes_to_the_buyers_address(
        self, django_capture_on_commit_callbacks
    ):
        order = acs_order()

        with mydata_enabled(), FakeAade() as aade:
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )

        [sent] = aade.receipts
        assert sent.is_delivery_note
        assert sent.transmission_failure is None
        assert "<city>Αθήνα</city>".encode() in sent.xml
        assert invoice.mydata_mark is not None
        # Stored with the submission, so the registered PDF prints it.
        movement = ReceiptMovement.from_json(invoice.movement)
        assert movement.delivery.postal_code == "10563"
        assert movement.loading.city == "Κηφισιά"
        assert movement.dispatch_date == timezone.localdate()

    def test_the_registered_pdf_prints_the_movement(
        self, django_capture_on_commit_callbacks
    ):

        order = acs_order()
        with mydata_enabled(), FakeAade():
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )

        with override("en"):
            html = render_to_string(
                "invoices/invoice.html",
                build_context(order, invoice, invoice.vat_breakdown, {}),
            )

        assert "Movement of goods" in html
        assert "Loading place: Τατοΐου 5, 14561 Κηφισιά" in html
        assert "Delivery place: Ερμού 10, 10563 Αθήνα" in html

    def test_a_station_order_goes_to_the_station(self):
        station = AcsStationFactory(
            address_line_1="Φερών 19", city="Αθήνα", postal_code="10434"
        )
        order = acs_order(
            delivery_kind=ShippingKind.PICKUP_POINT,
            station_destination=station,
        )

        movement = receipt_movement(Invoice(order=order, movement={}))
        assert movement is not None

        assert movement.delivery.street == "Φερών 19"
        assert movement.delivery.postal_code == "10434"

    def test_a_locker_order_goes_to_the_locker_whose_city_is_its_second_line(
        self,
    ):
        order = paid_order("boxnow")
        BoxNowLockerFactory(
            external_id="apm-747",
            address_line_1="ΛΕΩΦΟΡΟΣ ΚΗΦΙΣΙΑΣ 155",
            address_line_2="ΑΘΗΝΑ",
            postal_code="14661",
        )
        BoxNowShipmentFactory(order=order, locker_external_id="apm-747")

        movement = receipt_movement(Invoice(order=order, movement={}))
        assert movement is not None

        assert movement.delivery.city == "ΑΘΗΝΑ"
        assert movement.delivery.street == "ΛΕΩΦΟΡΟΣ ΚΗΦΙΣΙΑΣ 155"

    def test_an_order_the_merchant_delivers_keeps_a_plain_receipt(
        self, django_capture_on_commit_callbacks
    ):
        order = paid_order("flat_rate")
        type(order).objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED
        )
        order.refresh_from_db()

        with mydata_enabled(), FakeAade() as aade:
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )

        [sent] = aade.receipts
        assert not sent.is_delivery_note
        assert invoice.movement == {}

    def test_it_is_dated_the_day_it_is_issued(self):
        """The day the voucher is created: never the next business day after
        the cutoff, which would date the document after the movement
        started, and never earlier, which AADE refuses (error 280)."""
        movement = receipt_movement(Invoice(order=acs_order(), movement={}))
        assert movement is not None

        assert movement.dispatch_date == timezone.localdate()

    def test_a_document_sent_is_sent_again_as_issued(self):
        """Its dispatch date included, even once past: AADE does not apply
        error 280 to a ``transmissionFailure`` document, which was issued
        during the outage (its sandbox registered one dated the day before,
        2026-11-20). Only a refusal of its content rebuilds it; error 228
        means AADE holds it as it was sent."""
        order = acs_order()
        stored = receipt_movement(Invoice(order=order, movement={}))
        past = replace(
            stored, dispatch_date=timezone.localdate() - timedelta(days=2)
        )

        def sent_as(status, code=""):
            return Invoice(
                order=order,
                movement=past.as_json(),
                mydata_status=status,
                mydata_error_code=code,
            )

        assert receipt_movement(sent_as(MyDataStatus.SUBMITTED)) == past
        # AADE holds nothing under its uid: a plain resend is dated today
        # (error 280), one whose parcel left unregistered keeps its date.
        plain = sent_as(MyDataStatus.SUBMITTED)
        redated = receipt_movement(plain, nothing_registered=True)
        assert redated is not None
        assert redated.dispatch_date == timezone.localdate()
        plain.transmission_failed_at = timezone.now()
        assert receipt_movement(plain, nothing_registered=True) == past
        assert (
            receipt_movement(
                sent_as(MyDataStatus.REJECTED, ERROR_DUPLICATE_UID)
            )
            == past
        )
        # AADE refused it, so nothing was registered: it is built anew.
        for code in ("XSD", "BUILD", "101"):
            rebuilt = receipt_movement(sent_as(MyDataStatus.REJECTED, code))
            assert rebuilt is not None
            assert rebuilt.dispatch_date == timezone.localdate()

    def test_shipping_it_later_issues_nothing_again(
        self, django_capture_on_commit_callbacks
    ):
        order = acs_order()
        with mydata_enabled(), FakeAade() as aade:
            issue_receipt_of(order, django_capture_on_commit_callbacks)
            with django_capture_on_commit_callbacks(execute=True):
                OrderLifecycleService.update_order_status(
                    order, OrderStatus.SHIPPED
                )

        assert len(aade.receipts) == 1


def test_without_a_dispatch_point_the_receipt_waits_for_shipment_and_is_plain(
    django_capture_on_commit_callbacks,
):
    """A deploy never turns a store's courier receipts into refusals: until
    the dispatch point is set they are issued at SHIPPED, as before."""
    order = acs_order()

    with mydata_enabled(), FakeAade() as aade:
        with django_capture_on_commit_callbacks(execute=True):
            generate_order_invoice(order.id)
        assert not Invoice.objects.filter(order=order).exists()
        with django_capture_on_commit_callbacks(execute=True):
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

    [sent] = aade.receipts
    assert not sent.is_delivery_note
    assert Invoice.objects.get(order=order).movement == {}


class TestIssuedWhenTheShipmentIsLive:
    def test_a_store_that_issues_by_itself_gets_the_receipt_queued(self):
        with (
            mydata_enabled(),
            patch(
                "order.tasks.receipts.tenant_celery.dispatch_on_commit"
            ) as dispatch,
        ):
            issue_receipt_for_pickup(42)

        dispatch.assert_called_once_with(generate_order_invoice, [42])

    @pytest.mark.parametrize(
        "kwargs",
        [{"ready": False}, {"auto_submit": False}],
        ids=["issues-outside-the-platform", "issues-by-hand"],
    )
    def test_any_other_store_sees_nothing(self, kwargs):
        with (
            mydata_enabled(**kwargs),
            patch(
                "order.tasks.receipts.tenant_celery.dispatch_on_commit"
            ) as dispatch,
        ):
            issue_receipt_for_pickup(42)

        dispatch.assert_not_called()

    @pytest.mark.usefixtures("dispatch_point")
    def test_the_first_tracking_number_of_a_carrier_order_issues_it(
        self, django_capture_on_commit_callbacks
    ):
        """Where every carrier path records a live voucher or parcel. The
        carrier saves the voucher on its own locked shipment row, so the
        order's cached shipment is stale: what decides is the stored row."""

        order = acs_order(voucher=False)
        assert not order.acs_shipment.voucher_no
        AcsShipment.objects.filter(order=order).update(voucher_no="9810000747")

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            order.add_tracking_info("9810000747", "acs")

        [sent] = aade.receipts
        assert sent.is_delivery_note

    @pytest.mark.usefixtures("dispatch_point")
    def test_a_tracking_number_staff_type_without_a_voucher_does_not(
        self, django_capture_on_commit_callbacks
    ):
        order = acs_order(voucher=False)

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            add_tracking_info(
                order, "9810000747", "acs", auto_update_status=False
            )

        assert aade.sent == []

    @pytest.mark.usefixtures("dispatch_point")
    def test_a_voucher_recorded_over_a_number_staff_typed_issues_it(
        self, django_capture_on_commit_callbacks
    ):
        """Staff typed a tracking number before ACS held the parcel; the
        voucher recorded after it is still the carrier taking the parcel."""

        order = acs_order(voucher=False)
        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            add_tracking_info(
                order, "STAFF-TYPED-1", "acs", auto_update_status=False
            )
            assert aade.sent == []
            AcsShipment.objects.filter(order=order).update(
                voucher_no="9810000748"
            )
            order.add_tracking_info("9810000748", "acs")

        [sent] = aade.receipts
        assert sent.is_delivery_note

    @pytest.mark.usefixtures("dispatch_point")
    def test_a_voucher_staff_typed_before_it_was_adopted_issues_it(
        self, django_capture_on_commit_callbacks
    ):
        """Staff typed the voucher's own number before the voucher was
        adopted: recording it changes no value, and the carrier now holds
        the parcel all the same."""

        order = acs_order(voucher=False)
        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            add_tracking_info(
                order, "9810000749", "acs", auto_update_status=False
            )
            assert aade.sent == []
            AcsShipment.objects.filter(order=order).update(
                voucher_no="9810000749"
            )
            order.add_tracking_info("9810000749", "acs")

        [sent] = aade.receipts
        assert sent.is_delivery_note

    @pytest.mark.usefixtures("dispatch_point")
    def test_a_tracking_number_on_an_order_the_merchant_delivers_does_not(
        self, django_capture_on_commit_callbacks
    ):
        order = paid_order("flat_rate")

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            order.add_tracking_info("ELTA-1", "elta")

        assert aade.sent == []

    @pytest.mark.usefixtures("dispatch_point")
    @pytest.mark.parametrize("ready", [True, False])
    def test_the_voucher_never_waits_for_the_receipt(
        self, acs_configured_tenant, ready, django_capture_on_commit_callbacks
    ):
        """Whether or not the store issues through the platform, the voucher
        is created as before, with nothing sent to AADE before it returns:
        the receipt is issued after its commit (``ready=True``, the store
        that does issue, with its dispatch point set), or not at all."""

        order = acs_order(voucher=False)
        client = MagicMock()
        client.return_value.billing_code = "B"
        client.return_value.create_voucher.return_value = {
            "Voucher_No": "9810000748"
        }

        with (
            mydata_enabled(ready=ready),
            FakeAade() as aade,
            patch("shipping_acs.client.AcsClient", client),
            patch("django.db.transaction.on_commit", deferred_on_commit),
        ):
            with django_capture_on_commit_callbacks(execute=False) as hooks:
                shipment = AcsVoucherMinting.create_voucher_for_order(order)

            assert shipment.voucher_no == "9810000748"
            assert aade.sent == []
            assert not Invoice.objects.filter(order=order).exists()

            with django_capture_on_commit_callbacks(execute=True):
                for hook in hooks:
                    hook()

        assert len(aade.receipts) == (1 if ready else 0)


@pytest.mark.usefixtures("dispatch_point")
class TestTheReceiptReachesTheCustomerWithTheParcel:
    def test_not_before_the_parcel_leaves(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        with mydata_enabled(), FakeAade():
            invoice = issue_receipt_of(
                acs_order(), django_capture_on_commit_callbacks
            )

        assert invoice.mydata_mark is not None
        assert not invoice.is_deliverable()
        assert not emailed(mailoutbox, invoice)

    def test_when_it_ships(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        order = acs_order()
        with mydata_enabled(), FakeAade():
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )
            with django_capture_on_commit_callbacks(execute=True):
                OrderLifecycleService.update_order_status(
                    order, OrderStatus.SHIPPED
                )

        invoice.refresh_from_db()
        assert invoice.is_deliverable()
        assert emailed(mailoutbox, invoice)


@pytest.mark.usefixtures("dispatch_point")
class TestAMovementTheReceiptDoesNotCover:
    """The voucher made again after the receipt was registered: staff are
    told at SHIPPED, when the movement that took place is known."""

    def test_a_parcel_sent_elsewhere_is_flagged(
        self, django_capture_on_commit_callbacks, caplog
    ):
        order = acs_order()
        with mydata_enabled(), FakeAade():
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )
            type(order).objects.filter(pk=order.pk).update(
                street="Πατησίων", street_number="20", zipcode="10677"
            )
            order.refresh_from_db()
            with django_capture_on_commit_callbacks(execute=True):
                OrderLifecycleService.update_order_status(
                    order, OrderStatus.SHIPPED
                )

        [note] = [n for n in order_notes(order) if "movement indication" in n]
        assert invoice.invoice_number in note
        assert "Ερμού 10, 10563 Αθήνα" in note
        assert "Πατησίων 20, 10677 Αθήνα" in note
        assert any(r.levelname == "ERROR" for r in caplog.records)

    def test_a_parcel_that_left_too_late_is_flagged(
        self, django_capture_on_commit_callbacks
    ):
        order = acs_order()
        with mydata_enabled(), FakeAade():
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )
            Invoice.objects.filter(pk=invoice.pk).update(
                issue_date=timezone.localdate() - timedelta(days=6)
            )
            with django_capture_on_commit_callbacks(execute=True):
                OrderLifecycleService.update_order_status(
                    order, OrderStatus.SHIPPED
                )

        assert any("6 days after" in note for note in order_notes(order))

    def test_the_movement_as_declared_is_not_flagged(
        self, django_capture_on_commit_callbacks
    ):
        order = acs_order()
        with mydata_enabled(), FakeAade():
            issue_receipt_of(order, django_capture_on_commit_callbacks)
            with django_capture_on_commit_callbacks(execute=True):
                OrderLifecycleService.update_order_status(
                    order, OrderStatus.SHIPPED
                )

        assert not any("movement indication" in n for n in order_notes(order))
