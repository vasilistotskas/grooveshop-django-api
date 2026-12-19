"""A parcel reissued for an unpaid order is created once the payment lands,
however the press and the payment interleave.

"Create BoxNow parcel now" on a cancelled parcel of an order that still owes
its online payment resets the shipment and leaves the creation to the
payment, whose settlement dispatches it once it commits. A payment that
committed, and whose creation ran, between the press reading "unpaid" and
the reset committing, found the shipment still CANCELED (the creation does
nothing for it, with no retry and no alert), and the reset then left a
shipment nothing would create. The press now reads the payment and resets
under the order's row lock, which every payment settlement takes: a payment
that lands meanwhile waits for the reset and then dispatches a creation
that finds it.

These tests commit for real: the payment runs on a connection of its own.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.payments.stripe_settlement import settle_checkout_session
from pay_way.factories import PayWayFactory
from shipping.models import ShippingProvider
from shipping_boxnow.admin.shipment import BoxNowShipmentAdmin
from shipping_boxnow.enum import BoxNowParcelState
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.cancellation import BoxNowCancellation
from tests.utils.concurrency import Worker, in_thread

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.assert_english,
]

TASK = "shipping_boxnow.tasks.create_boxnow_shipment_for_order.apply_async"
WAIT = 10


def _cancelled_parcel_of_an_unpaid_order() -> BoxNowShipment:
    order = OrderFactory(
        num_order_items=1,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        pay_way=PayWayFactory.create_online_payment(),
        shipping_provider=ShippingProvider.objects.get(code="boxnow"),
        shipping_kind="pickup_point",
    )
    assert order.awaits_online_payment
    return BoxNowShipmentFactory.create(
        order=order,
        with_parcel=True,
        parcel_state=BoxNowParcelState.CANCELED,
    )


def _press(shipment: BoxNowShipment) -> list[str]:
    request = RequestFactory().post("/", {"_form_submitted": "on"})
    request.user = get_user_model()(id=1, username="staff", is_superuser=True)
    request.session = {}
    request._messages = FallbackStorage(request)
    admin = BoxNowShipmentAdmin(BoxNowShipment, AdminSite())
    admin.create_parcel_action(request, shipment.pk)
    return [str(m) for m in request._messages]


def test_a_payment_landing_during_the_reset_creates_the_new_parcel(
    monkeypatch,
):
    shipment = _cancelled_parcel_of_an_unpaid_order()
    order = shipment.order
    owed = order.calculate_order_total_amount()
    errors: list[BaseException] = []
    payment_waited: list[bool] = []
    payments: list[Worker] = []

    def pay() -> None:
        settle_checkout_session(
            order.pk,
            session_id="cs_reissue_1",
            payment_intent_id="pi_reissue_1",
            captured=owed,
        )

    reset = BoxNowCancellation.reset_shipment_for_reissue

    def payment_lands_then_reset(locked: BoxNowShipment) -> None:
        # The press has decided the order is unpaid: the payment arrives
        # now, on its own connection, and settles if nothing holds it.
        payment = in_thread(pay, errors)
        payment_waited.append(payment.blocked_within(WAIT))
        payments.append(payment)
        reset(locked)

    monkeypatch.setattr(
        BoxNowCancellation,
        "reset_shipment_for_reissue",
        staticmethod(payment_lands_then_reset),
    )

    # A creation runs the moment it is dispatched, as an idle worker runs
    # it, and its first decision is the shipment's state: CANCELED is a
    # dispatch from before the cancel and creates nothing.
    found: list[str] = []

    def create(*_args, **_kwargs) -> None:
        found.append(
            BoxNowShipment.objects.values_list("parcel_state", flat=True).get(
                pk=shipment.pk
            )
        )

    with patch(TASK, side_effect=create):
        messages = _press(shipment)
        for payment in payments:
            payment.finish(WAIT)

    assert errors == []
    assert found == [BoxNowParcelState.PENDING_CREATION]
    assert payment_waited == [True]
    assert messages == [
        (
            f"Cancelled parcel reset. Order #{order.pk} has not been paid "
            "yet — a new parcel is created automatically once the online "
            "payment is confirmed."
        )
    ]
    shipment.refresh_from_db()
    assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
    assert shipment.parcel_id is None
