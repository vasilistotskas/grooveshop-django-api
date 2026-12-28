"""A returned parcel followed until its carrier reports it back (#1103).

The return receipt (10.2) waits for the carrier to say that the store has the
parcel again. These tests go through the polling batches themselves, which
decide whether that report is ever read, and through the outcomes that are not
a return.
"""

from __future__ import annotations

from datetime import timedelta
from itertools import product
from unittest.mock import patch

import pytest
from django.utils import timezone

from order.accounting.return_documents import (
    orders_owing_return_receipt,
    request_return_receipt,
    return_receipt_refusal,
)
from order.enum.status import OrderStatus
from order.models import Order, OrderHistory, ReturnReceipt
from order.tasks.returns import issue_return_receipt
from shipping.exceptions import CarrierError
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment
from shipping_acs.models.shipment import BACK_IN_STORE
from shipping_acs.tasks.tracking import (
    poll_acs_tracking_batch,
    poll_acs_tracking_one,
)
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.tasks import poll_boxnow_tracking_batch
from tests.integration.order.test_return_receipt import (
    _acs_client,
    _boxnow_webhook,
    _mark,
    _shipped_acs,
    _shipped_boxnow,
)
from tests.integration.shipping.support import CARRIERS, Parcel
from tests.utils.mydata import mydata_enabled
from tests.utils.receipt_movement import (
    order_notes,
    registered_cod_receipt,
    staff_cancel,
)
from tests.utils.voucher_states import add_shipment

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("returns_in_force"),
]


def _acs_batch(*, returned: bool, delivered: bool = True) -> dict:
    """One run of the ACS polling batch, each poll it dispatches run at once."""
    AcsShipment.objects.update(next_poll_at=None)

    def run_now(args, **_options):
        poll_acs_tracking_one(*args)

    with (
        patch(
            "shipping_acs.tasks.tracking.common.skip_if_acs_unconfigured",
            return_value=False,
        ),
        patch(
            "shipping_acs.tasks.tracking.poll_acs_tracking_one.apply_async",
            side_effect=run_now,
        ),
        patch(
            "shipping_acs.client.AcsClient",
            _acs_client(returned=returned, delivered=delivered),
        ),
    ):
        return poll_acs_tracking_batch()


@pytest.fixture
def canceled_on_the_road(aade, django_capture_on_commit_callbacks):
    """An order canceled after ACS took its parcel: CANCELED, its receipt in
    force."""
    order, invoice = registered_cod_receipt(django_capture_on_commit_callbacks)
    staff_cancel(
        order,
        django_capture_on_commit_callbacks,
        side_effect=CarrierError("voucher on a pickup list"),
    )
    order.refresh_from_db()
    assert order.status == OrderStatus.CANCELED
    return order, invoice


class TestTheParcelOfACanceledOrder:
    def test_the_batch_follows_it_until_it_is_back(
        self, aade, commit, canceled_on_the_road
    ):
        order, invoice = canceled_on_the_road

        with commit():
            assert _acs_batch(returned=True) == {"dispatched": 1}

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)
        assert aade.closed == [invoice.mydata_qr_url]
        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED
        # Over: nothing is left to follow.
        assert _acs_batch(returned=True) == {"dispatched": 0}

    def test_the_customer_hears_nothing_of_it(
        self, aade, commit, canceled_on_the_road
    ):
        client = _acs_client(returned=False, delivered=False)
        client.return_value.tracking_summary.return_value["shipment_status"] = (
            "4"
        )

        with (
            patch(
                "tests.integration.order.test_return_receipt_tracking."
                "_acs_client",
                return_value=client,
            ),
            patch(
                "shipping_acs.services.tracking.tenant_celery."
                "dispatch_on_commit"
            ) as dispatched,
            commit(),
        ):
            _acs_batch(returned=False)

        shipment = AcsShipment.objects.get(order=canceled_on_the_road[0])
        assert shipment.shipment_state == AcsShipmentState.OUT_FOR_DELIVERY
        assert shipment.arrival_notified_at is None
        dispatched.assert_not_called()

    def test_it_is_not_followed_for_ever(
        self, aade, settings, canceled_on_the_road
    ):
        order, _invoice = canceled_on_the_road
        Order.objects.filter(pk=order.pk).update(
            status_updated_at=timezone.now()
            - timedelta(days=settings.RETURNED_PARCEL_WATCH_DAYS, hours=1)
        )

        assert _acs_batch(returned=True) == {"dispatched": 0}

    def test_staff_issue_it_when_the_carrier_never_reports_it(
        self, aade, commit, canceled_on_the_road
    ):
        """A canceled order cannot be marked as returned."""
        order, invoice = canceled_on_the_road
        with commit():
            assert issue_return_receipt(order.pk) is None

        with commit():
            issue_return_receipt(order.pk, by_staff=True)

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)


class TestAParcelOnItsWayBack:
    """``returned_flag`` alone: ACS turned the parcel around and the store
    does not have it yet. The order is RETURNED, its return receipt waits."""

    def test_it_is_followed_until_it_is_delivered_back(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)

        with commit():
            _acs_batch(returned=True, delivered=False)

        assert aade.returns == []
        order.refresh_from_db()
        assert order.status == OrderStatus.RETURNED
        [note] = [n for n in order_notes(order) if "eturn receipt" in n]
        assert "it is on its way back, or lost or missing" in note
        shipment = AcsShipment.objects.get(order=order)
        assert shipment.shipment_state == AcsShipmentState.RETURNED
        asked_again = shipment.next_poll_at - timezone.now()
        assert timedelta(hours=5) < asked_again <= timedelta(hours=6)

        with commit():
            assert _acs_batch(returned=True) == {"dispatched": 1}

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)
        assert _acs_batch(returned=True) == {"dispatched": 0}

    def test_not_for_ever(
        self, aade, settings, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        with commit():
            _acs_batch(returned=True, delivered=False)
        Order.objects.filter(pk=order.pk).update(
            status_updated_at=timezone.now()
            - timedelta(days=settings.RETURNED_PARCEL_WATCH_DAYS, hours=1)
        )

        assert _acs_batch(returned=True) == {"dispatched": 0}

    def test_one_that_owes_nothing_is_not_followed(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """Its receipt declared no movement."""
        _order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        with commit():
            _acs_batch(returned=True, delivered=False)
        type(invoice).objects.filter(pk=invoice.pk).update(movement={})

        assert _acs_batch(returned=True) == {"dispatched": 0}

    def test_staff_who_have_it_already_issue_it(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        with commit():
            _acs_batch(returned=True, delivered=False)

        with commit():
            issue_return_receipt(order.pk, by_staff=True)

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)


class TestAnExpiredParcel:
    @pytest.fixture
    def expired(self, aade, commit, django_capture_on_commit_callbacks):
        shipment, invoice = _shipped_boxnow(django_capture_on_commit_callbacks)
        with commit():
            _boxnow_webhook(shipment, "expired")
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.EXPIRED
        return shipment, invoice

    @staticmethod
    def _polled(shipment, *, last_polled_at=None, last_event_at=None) -> bool:
        """Whether the batch asks BOX NOW about *shipment*."""
        BoxNowShipment.objects.filter(pk=shipment.pk).update(
            last_polled_at=last_polled_at,
            last_event_at=last_event_at or timezone.now(),
        )
        with (
            patch("shipping_boxnow.tasks.common.is_configured") as configured,
            patch(
                "shipping_boxnow.tasks.poll_boxnow_tracking_one.apply_async"
            ) as asked,
        ):
            configured.return_value = True
            poll_boxnow_tracking_batch()
        return asked.called

    def test_its_return_is_asked_about_when_the_webhook_is_lost(
        self, expired, settings
    ):
        shipment, _invoice = expired
        now = timezone.now()
        hours = settings.RETURNING_PARCEL_POLL_HOURS

        assert self._polled(shipment)
        assert self._polled(
            shipment, last_polled_at=now - timedelta(hours=hours, minutes=1)
        )
        # Days, not minutes: it is not asked at every run.
        assert not self._polled(
            shipment, last_polled_at=now - timedelta(hours=hours - 1)
        )

    def test_not_for_ever(self, expired, settings):
        shipment, _invoice = expired

        assert not self._polled(
            shipment,
            last_event_at=timezone.now()
            - timedelta(days=settings.RETURNED_PARCEL_WATCH_DAYS, hours=1),
        )


class TestABoxNowEventThatIsNotTheReturn:
    def test_a_scan_on_the_way_back_does_not_say_the_store_has_it(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        shipment, _invoice = _shipped_boxnow(django_capture_on_commit_callbacks)
        with commit():
            _boxnow_webhook(shipment, "expired")
            _boxnow_webhook(shipment, "in-depot")
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.IN_DEPOT

        with commit():
            assert issue_return_receipt(shipment.order_id) is None

        assert aade.returns == []
        assert not orders_owing_return_receipt().exists()

    def test_nor_does_an_expiry_that_arrives_late(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """The older event leaves the parcel's state alone, and says that the
        depot scan after it was on the way back."""
        shipment, _invoice = _shipped_boxnow(django_capture_on_commit_callbacks)
        with commit():
            _boxnow_webhook(shipment, "in-depot")
        later = timezone.now() + timedelta(hours=1)
        shipment.events.update(event_time=later)
        BoxNowShipment.objects.filter(pk=shipment.pk).update(
            last_event_at=later
        )
        order = Order.objects.get(pk=shipment.order_id)
        assert order.status != OrderStatus.RETURNED

        with commit():
            _boxnow_webhook(shipment, "expired")

        order.refresh_from_db()
        assert order.status == OrderStatus.RETURNED
        assert aade.returns == []
        assert not ReturnReceipt.objects.exists()


class TestACanceledParcel:
    def test_box_now_cancels_one_only_before_the_pickup(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """It never left the store: staff cannot issue one either."""
        shipment, _invoice = _shipped_boxnow(django_capture_on_commit_callbacks)
        BoxNowShipment.objects.filter(pk=shipment.pk).update(
            parcel_state=BoxNowParcelState.CANCELED
        )
        order = Order.objects.get(pk=shipment.order_id)

        with commit():
            _mark(order, OrderStatus.RETURNED)
        with commit():
            issue_return_receipt(order.pk, by_staff=True)

        assert aade.returns == []
        assert not ReturnReceipt.objects.exists()
        [note] = [n for n in order_notes(order) if "eturn receipt" in n]
        assert "it never left the store" in note

    def test_a_canceled_acs_voucher_is_left_to_staff(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        AcsShipment.objects.filter(order=order).update(
            shipment_state=AcsShipmentState.CANCELED
        )

        with commit():
            _mark(order, OrderStatus.RETURNED)

        assert aade.returns == []
        [note] = [n for n in order_notes(order) if "eturn receipt" in n]
        assert "does not say whether the carrier had already taken" in note

        with commit():
            issue_return_receipt(order.pk, by_staff=True)

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)


class TestAParcelTheOrderDoesNotFollow:
    """The receipt declared the movement of the first parcel. What the order
    says since staff sent another is of that one (#1479)."""

    @pytest.fixture
    def replaced(self, aade, django_capture_on_commit_callbacks):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        Order.objects.filter(pk=order.pk).update(
            tracking_number="EL-B", shipping_carrier="ELTA"
        )
        return order, invoice

    @pytest.mark.parametrize(
        "status", [None, OrderStatus.DELIVERED, OrderStatus.RETURNED]
    )
    def test_its_return_is_receipted_whatever_the_order_says(
        self, aade, commit, replaced, status
    ):
        order, invoice = replaced
        with commit():
            if status:
                _mark(order, status)
        # On the road still, whatever became of the other one.
        assert aade.returns == []
        assert not orders_owing_return_receipt().exists()

        with commit():
            assert _acs_batch(returned=True) == {"dispatched": 1}

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)

    @pytest.mark.parametrize("status", [None, OrderStatus.DELIVERED])
    def test_a_store_that_issues_by_hand_finds_it_owed(
        self, commit, replaced, status
    ):
        order, _invoice = replaced
        with mydata_enabled(auto_submit=False), commit():
            if status:
                _mark(order, status)
            _acs_batch(returned=True)

        assert list(orders_owing_return_receipt()) == [order]

    def test_its_delivery_owes_none(self, aade, commit, replaced):
        order, _invoice = replaced

        with commit():
            _mark(order, OrderStatus.RETURNED)
            _acs_batch(returned=False)

        assert aade.returns == []
        assert not orders_owing_return_receipt().exists()


class TestAParcelOfEachCourier:
    """Rows 22 to 26 of ``docs/order/replaced-parcel.md``: A, of the order's
    own courier, whose movement the receipt declared, and B of the other one,
    which the order follows. A's courier alone decides."""

    @pytest.fixture(params=["acs", "boxnow"])
    def both(
        self, request, aade, monkeypatch, django_capture_on_commit_callbacks
    ):
        if request.param == "acs":
            order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        else:
            shipment, invoice = _shipped_boxnow(
                django_capture_on_commit_callbacks
            )
            order = shipment.order
        (other,) = set(CARRIERS) - {request.param}
        add_shipment(order, other, "live")
        a, b = (
            Parcel(code, order, monkeypatch) for code in (request.param, other)
        )
        Order.objects.filter(pk=order.pk).update(
            tracking_number=b.number, shipping_carrier=other
        )
        for parcel in (a, b):
            type(parcel.row).objects.update(last_event_at=timezone.now())
        return a, b, invoice

    @pytest.mark.parametrize(
        ("row", "reports", "issued"),
        [
            (22, [("a", "delivered"), ("b", "back")], False),
            (23, [("a", "back"), ("b", "delivered")], True),
            (24, [("b", "back")], False),
            (24, [("b", "back"), ("a", "back")], True),
            (25, [("b", "delivered"), ("a", "coming_back")], False),
        ],
    )
    def test_the_first_one_decides(
        self, aade, commit, both, row, reports, issued
    ):
        a, b, invoice = both
        with mydata_enabled(auto_submit=False), commit():
            for which, what in reports:
                {"a": a, "b": b}[which].reports(what)
        assert orders_owing_return_receipt().exists() is issued
        assert not any(
            "was marked as delivered" in note for note in order_notes(a.order)
        )

        with mydata_enabled(), commit():
            request_return_receipt(a.order.pk)

        assert [sent.connected for sent in aade.returns] == (
            [str(invoice.mydata_mark)] if issued else []
        )

    def test_row_26_a_canceled_one_gives_way(self, aade, commit, both):
        a, b, invoice = both
        field = {"acs": "shipment_state", "boxnow": "parcel_state"}[a.code]
        type(a.row).objects.filter(pk=a.row.pk).update(**{field: "canceled"})

        with commit():
            b.reports("back")

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)

    @pytest.mark.parametrize("follows", ["a", "b", "by hand", "none"])
    def test_the_list_and_the_issuer_agree(self, both, follows):
        """In every state of the two parcels and of the order."""
        a, b, invoice = both
        number, courier = {
            "a": (a.number, a.code),
            "b": (b.number, b.code),
            "by hand": ("EL-C", "ELTA"),
            "none": ("", ""),
        }[follows]
        now = timezone.now()
        ends = {
            "acs": [
                {
                    "shipment_state": state,
                    "returned_flag": "",
                    "delivery_flag": "",
                }
                for state in ("in_transit", "delivered", "lost", "canceled")
            ]
            + [{"shipment_state": "returned", **BACK_IN_STORE}],
            "boxnow": [
                {"parcel_state": state}
                for state in (
                    "in_depot",
                    "delivered",
                    "lost",
                    "canceled",
                    "returned",
                )
            ],
        }
        seen = set()
        for of_a, of_b, status in product(
            ends[a.code],
            ends[b.code],
            (OrderStatus.SHIPPED, OrderStatus.DELIVERED, OrderStatus.RETURNED),
        ):
            for parcel, end in ((a, of_a), (b, of_b)):
                type(parcel.row).objects.filter(pk=parcel.row.pk).update(
                    last_event_at=now, **end
                )
            Order.objects.filter(pk=a.order.pk).update(
                tracking_number=number, shipping_carrier=courier, status=status
            )
            OrderHistory.objects.filter(
                order=a.order, change_type="STATUS"
            ).delete()
            order = Order.objects.get(pk=a.order.pk)
            if status != OrderStatus.SHIPPED:
                OrderHistory.log_status_change(
                    order=order,
                    previous_status=OrderStatus.SHIPPED,
                    new_status=status,
                )
            owed = return_receipt_refusal(order, invoice) is None
            assert orders_owing_return_receipt().exists() is owed, (
                of_a,
                of_b,
                status,
            )
            seen.add(owed)
        assert seen == {True, False}
