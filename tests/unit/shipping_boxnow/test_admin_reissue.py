"""``Create BoxNow parcel now`` also replaces a cancelled parcel.

A cancelled parcel keeps its ``delivery_request_id``, and the creation task
returns an existing shipment unchanged, so a cancelled-before-pickup order
could never be shipped again. ACS has a reissue path; the button now resets
the cancelled parcel first, as long as the order itself is still wanted.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django.utils import timezone
from kombu.exceptions import OperationalError

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from pay_way.factories import PayWayFactory
from shipping.services import ShippingService
from shipping_boxnow.admin.shipment import BoxNowShipmentAdmin
from shipping_boxnow.enum import BoxNowParcelState
from shipping_boxnow.exceptions import BoxNowBusyError
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.tasks import create_boxnow_shipment_for_order
from tenant.models import DeferredDispatch
from tests.utils.dispatch import assert_published_once

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

TASK = "shipping_boxnow.tasks.create_boxnow_shipment_for_order.apply_async"


def _press(shipment):
    request = RequestFactory().post("/", {"_form_submitted": "on"})
    request.user = get_user_model()(id=1, username="staff", is_superuser=True)
    request.session = {}
    request._messages = FallbackStorage(request)
    admin = BoxNowShipmentAdmin(BoxNowShipment, AdminSite())
    response = admin.create_parcel_action(request, shipment.pk)
    return response, [str(m) for m in request._messages]


def _release(shipment):
    request = RequestFactory().post("/", {"_form_submitted": "on"})
    request.user = get_user_model()(id=1, username="staff", is_superuser=True)
    request.session = {}
    request._messages = FallbackStorage(request)
    admin = BoxNowShipmentAdmin(BoxNowShipment, AdminSite())
    admin.release_delivery_lock_action(request, shipment.pk)
    return [str(m) for m in request._messages]


def _handed_to_staff():
    """A shipment whose creation BoxNow may have completed, handed to staff
    (``staff_check_at``): the order's delivery is locked."""
    return BoxNowShipmentFactory(
        order=OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        ),
        parcel_state=BoxNowParcelState.PENDING_CREATION,
        metadata={"staff_check_at": "2026-12-18T10:00:00+00:00"},
    )


def _cancelled(order_status=OrderStatus.PROCESSING):
    order = OrderFactory(
        status=order_status, payment_status=PaymentStatus.COMPLETED
    )
    return BoxNowShipmentFactory(
        order=order,
        with_parcel=True,
        parcel_state=BoxNowParcelState.CANCELED,
    )


def test_a_cancelled_parcel_is_reset_and_a_new_one_requested():
    shipment = _cancelled()
    old_request = shipment.delivery_request_id

    with patch(TASK) as task:
        _press(shipment)

    assert_published_once(task, [shipment.order_id])
    shipment.refresh_from_db()
    assert shipment.delivery_request_id is None
    assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
    assert shipment.metadata["previous_parcels"][0]["delivery_request_id"] == (
        old_request
    )


def _awaiting_payment_order(status=OrderStatus.PENDING):
    order = OrderFactory(
        status=status,
        payment_status=PaymentStatus.PENDING,
        pay_way=PayWayFactory.create_online_payment(),
    )
    assert order.awaits_online_payment
    return order


def test_a_cancelled_parcel_of_an_unpaid_order_is_reset_for_the_payment():
    """The payment's own dispatch creates the parcel, and the creation
    refuses a shipment that is still canceled: the button resets it now."""
    shipment = BoxNowShipmentFactory(
        order=_awaiting_payment_order(),
        with_parcel=True,
        parcel_state=BoxNowParcelState.CANCELED,
    )
    old_parcel = shipment.parcel_id

    with patch(TASK) as task:
        _response, messages = _press(shipment)

    task.assert_not_called()
    shipment.refresh_from_db()
    assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
    assert shipment.parcel_id is None
    assert shipment.metadata["previous_parcels"][0]["parcel_id"] == old_parcel
    assert messages == [
        (
            f"Cancelled parcel reset. Order #{shipment.order_id} has not "
            "been paid yet — a new parcel is created automatically once the "
            "online payment is confirmed."
        )
    ]


def test_an_unpaid_order_whose_shipment_is_waiting_is_only_told_so():
    shipment = BoxNowShipmentFactory(
        order=_awaiting_payment_order(),
        parcel_state=BoxNowParcelState.PENDING_CREATION,
    )

    with patch(TASK) as task:
        _response, messages = _press(shipment)

    task.assert_not_called()
    shipment.refresh_from_db()
    assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
    assert messages == [
        (
            f"Order #{shipment.order_id} has not been paid yet — the parcel "
            "is created automatically once the online payment is confirmed."
        )
    ]


def test_a_cancelled_parcel_of_a_cancelled_unpaid_order_is_left_alone():
    shipment = BoxNowShipmentFactory(
        order=_awaiting_payment_order(status=OrderStatus.CANCELED),
        with_parcel=True,
        parcel_state=BoxNowParcelState.CANCELED,
    )

    with patch(TASK) as task:
        _response, messages = _press(shipment)

    task.assert_not_called()
    shipment.refresh_from_db()
    assert shipment.parcel_state == BoxNowParcelState.CANCELED
    assert shipment.parcel_id is not None
    assert messages == [
        (
            f"Order #{shipment.order_id} is deleted or canceled, or its payment was "
            "refunded in full — a parcel would ship an order nobody pays for."
        )
    ]


def test_a_cancelled_order_is_not_shipped_again():
    shipment = _cancelled(order_status=OrderStatus.CANCELED)

    with patch(TASK) as task:
        _response, messages = _press(shipment)

    task.assert_not_called()
    shipment.refresh_from_db()
    assert shipment.parcel_state == BoxNowParcelState.CANCELED
    assert any("canceled" in m for m in messages)


def test_a_live_parcel_is_left_alone():
    shipment = BoxNowShipmentFactory(
        with_parcel=True, parcel_state=BoxNowParcelState.NEW
    )
    parcel = shipment.parcel_id

    with patch(TASK) as task:
        _press(shipment)

    task.assert_not_called()
    shipment.refresh_from_db()
    assert shipment.parcel_id == parcel


def test_a_parcel_taken_over_after_p410_is_left_alone():
    """A parcel taken over from BoxNow's listing has no delivery request id.

    The creation task already returns it unchanged, so the button must not
    claim to create one.
    """
    shipment = BoxNowShipmentFactory(
        order=OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        ),
        with_parcel=True,
        parcel_state=BoxNowParcelState.NEW,
    )
    BoxNowShipment.objects.filter(pk=shipment.pk).update(
        delivery_request_id=None
    )
    shipment.refresh_from_db()

    with patch(TASK) as task:
        _response, messages = _press(shipment)

    task.assert_not_called()
    assert messages == ["This shipment already has a BoxNow parcel."]


def test_a_broker_failure_after_the_reset_keeps_the_request():
    shipment = _cancelled()

    with patch(
        TASK, side_effect=OperationalError("broker unreachable")
    ) as task:
        response, _messages = _press(shipment)

    task.assert_called_once()
    assert response["HX-Redirect"].endswith(
        f"/shipping_boxnow/boxnowshipment/{shipment.pk}/change/"
    )
    shipment.refresh_from_db()
    assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
    row = DeferredDispatch.objects.get()
    assert row.task_name == create_boxnow_shipment_for_order.name
    assert row.args == [shipment.order_id]


def test_staff_who_checked_boxnow_release_the_delivery_lock():
    shipment = _handed_to_staff()
    assert ShippingService.has_live_voucher(shipment.order)

    messages = _release(shipment)

    shipment.refresh_from_db()
    assert shipment.metadata["staff_check_at"] is None
    assert not ShippingService.has_live_voucher(shipment.order)
    assert messages == ["The order's delivery is unlocked."]


def test_releasing_a_shipment_with_nothing_to_check_says_so():
    shipment = BoxNowShipmentFactory(
        parcel_state=BoxNowParcelState.PENDING_CREATION
    )

    messages = _release(shipment)

    assert messages == ["This shipment has no check to release."]


def test_requesting_a_new_parcel_says_boxnow_holds_none_and_releases_the_lock():
    """The alerts that hand the creation to staff say to press "Create
    BoxNow parcel now" only if BoxNow holds no parcel for the order."""
    shipment = _handed_to_staff()

    with patch(TASK) as task:
        _press(shipment)

    assert_published_once(task, [shipment.order_id])
    shipment.refresh_from_db()
    assert shipment.metadata["staff_check_at"] is None
    assert not ShippingService.has_live_voucher(shipment.order)


OLD = "2026-12-18T10:00:00+00:00"


def _with_an_orphan(*, parcel_state):
    """A shipment whose saved parcel is *parcel_state* and beside which a
    race minted a second one BoxNow may still hold."""
    return BoxNowShipmentFactory(
        order=OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        ),
        with_parcel=True,
        parcel_state=parcel_state,
        metadata={
            "orphan_delivery_requests": [
                {"parcel_id": "9219709202", "minted_at": OLD}
            ]
        },
    )


def test_releasing_an_orphan_beside_a_live_parcel_says_the_order_stays_locked():
    shipment = _with_an_orphan(parcel_state=BoxNowParcelState.NEW)

    messages = _release(shipment)

    assert messages == [
        "1 parcel marked as dealt with.",
        (
            "The order's delivery stays locked: it still has a live voucher "
            "or parcel, or a request in flight."
        ),
    ]
    assert ShippingService.has_live_voucher(shipment.order)


def test_releasing_the_last_unresolved_parcel_unlocks_the_order():
    shipment = _with_an_orphan(parcel_state=BoxNowParcelState.CANCELED)

    messages = _release(shipment)

    assert messages == [
        "1 parcel marked as dealt with.",
        "The order's delivery is unlocked.",
    ]
    assert not ShippingService.has_live_voucher(shipment.order)


def test_a_parcel_whose_cancel_is_still_running_is_not_released():
    """Resolving it would let a reissue pass the guard that waits for the
    cancel, and adopt the parcel the cancel is about to cancel."""
    recently = timezone.now().isoformat()
    shipment = BoxNowShipmentFactory(
        order=OrderFactory(
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
        ),
        parcel_state=BoxNowParcelState.CANCELED,
        metadata={
            "minted_after_cancel": [
                {"parcel_id": "9219709201", "minted_at": recently}
            ]
        },
    )

    messages = _release(shipment)

    assert messages == [
        (
            "A parcel created after the cancel is still being cancelled at "
            "BOX NOW, so it was not released: try again in a few minutes."
        )
    ]
    shipment.refresh_from_db()
    assert (
        "staff_resolved_at" not in shipment.metadata["minted_after_cancel"][0]
    )
    assert ShippingService.has_live_voucher(shipment.order)
    with pytest.raises(BoxNowBusyError):
        BoxNowCancellation.reset_shipment_for_reissue(shipment)


def test_a_new_parcel_is_not_requested_over_an_unresolved_one():
    """Pressing "Create" is not a statement that the parcels BoxNow may still
    hold were dealt with: the explicit release is."""
    shipment = _with_an_orphan(parcel_state=BoxNowParcelState.CANCELED)

    with patch(TASK) as task:
        _response, messages = _press(shipment)

    task.assert_not_called()
    assert len(messages) == 1
    assert "Release the order's delivery lock" in messages[0]
    shipment.refresh_from_db()
    assert shipment.parcel_state == BoxNowParcelState.CANCELED
    assert (
        "staff_resolved_at"
        not in shipment.metadata["orphan_delivery_requests"][0]
    )

    _release(shipment)
    with patch(TASK) as task:
        _press(shipment)

    assert_published_once(task, [shipment.order_id])
