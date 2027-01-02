"""The voucher of an order whose pay way staff changed before it was made
(#1565): what the courier collects was fixed at checkout, so a parcel changed
to payment at the locker was given away, and one changed from cash asked for
the money again."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from djmoney.money import Money

from order.factories.order import OrderFactory
from order.lifecycle.pay_way_change import change_pay_way
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping.enum import ShippingKind
from shipping.models import ShippingProvider
from shipping.services import ShippingService
from shipping_acs.models import AcsShipment
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.creation import BoxNowShipmentCreation

pytestmark = pytest.mark.django_db

OWED = Money("25.50", "EUR")


def _changed(
    courier: str,
    kind: ShippingKind,
    *ways: PaySettlement,
    asked_before: bool = False,
) -> Order:
    """An order whose shipment row checkout wrote for the first of *ways*,
    changed to the others in turn. *asked_before*: a first request for its
    voucher was refused."""
    first, *then = (
        PayWayFactory(settlement=way, provider_code="offline") for way in ways
    )
    order = OrderFactory(
        num_order_items=0,
        status="PENDING",
        payment_status="PENDING",
        pay_way=first,
        payment_id=None,
        amount_due=OWED,
        shipping_provider=ShippingProvider.objects.get(code=courier),
        shipping_kind=kind,
        tracking_number="",
        shipping_carrier="",
        metadata={},
    )
    ShippingService.create_shipment_row_for_order(
        order, payload={"boxnow_locker_id": "4"}
    )
    if asked_before:
        AcsShipment.objects.filter(order=order).update(cod_amount=OWED)
        BoxNowShipment.objects.filter(order=order).update(
            amount_to_be_collected=OWED
        )
    with patch.object(ShippingService, "dispatch_create_shipment_task"):
        for way in then:
            change_pay_way(order.pk, way.pk, by="staff@example.com")
    return Order.objects.get(pk=order.pk)


@pytest.mark.parametrize("asked_before", [False, True])
@pytest.mark.parametrize(
    ("ways", "collects", "products"),
    [
        ((PaySettlement.ONLINE, PaySettlement.COURIER_CASH), "25,50", "COD"),
        (
            (PaySettlement.OFFLINE_TRANSFER, PaySettlement.COURIER_CASH),
            "25,50",
            "COD",
        ),
        (
            (PaySettlement.COURIER_CASH, PaySettlement.OFFLINE_TRANSFER),
            "0,00",
            None,
        ),
        (
            (
                PaySettlement.COURIER_CASH,
                PaySettlement.OFFLINE_TRANSFER,
                PaySettlement.COURIER_CASH,
            ),
            "25,50",
            "COD",
        ),
    ],
    ids=["card to cash", "transfer to cash", "cash to transfer", "and back"],
)
def test_acs(ways, collects, products, asked_before):
    order = _changed(
        "acs", ShippingKind.HOME_DELIVERY, *ways, asked_before=asked_before
    )
    client = MagicMock(billing_code="TEST")
    client.create_voucher.return_value = {"Voucher_No": "7227891234"}

    with patch("shipping_acs.client.AcsClient", return_value=client):
        AcsVoucherMinting.create_voucher_for_order(order)

    asked = client.create_voucher.call_args.args[0]
    assert asked["Cod_Ammount"] == collects
    assert asked.get("Acs_Delivery_Products") == products


@pytest.mark.usefixtures("boxnow_configured_tenant")
@pytest.mark.parametrize("asked_before", [False, True])
@pytest.mark.parametrize(
    ("ways", "mode", "collects"),
    [
        (
            (PaySettlement.ONLINE, PaySettlement.CARRIER_TERMINAL),
            "cod",
            "25.50",
        ),
        (
            (PaySettlement.OFFLINE_TRANSFER, PaySettlement.CARRIER_TERMINAL),
            "cod",
            "25.50",
        ),
        (
            (PaySettlement.CARRIER_TERMINAL, PaySettlement.OFFLINE_TRANSFER),
            "prepaid",
            "0.00",
        ),
    ],
    ids=["card to locker", "transfer to locker", "locker to transfer"],
)
def test_boxnow(ways, mode, collects, asked_before):
    order = _changed(
        "boxnow", ShippingKind.PICKUP_POINT, *ways, asked_before=asked_before
    )
    client = MagicMock()
    client.create_delivery_request.return_value = {
        "id": "42224",
        "parcels": [{"id": "9219709201"}],
    }

    with patch("shipping_boxnow.client.BoxNowClient", return_value=client):
        BoxNowShipmentCreation.create_shipment_for_order(order)

    asked = client.create_delivery_request.call_args.args[0]
    assert asked["paymentMode"] == mode
    assert asked["amountToBeCollected"] == collects


@pytest.mark.parametrize(
    ("was", "to", "mode"),
    [
        (PaySettlement.ONLINE, PaySettlement.COURIER_CASH, "prepaid"),
        (PaySettlement.CARRIER_TERMINAL, PaySettlement.COURIER_CASH, "cod"),
        (
            PaySettlement.CARRIER_TERMINAL,
            PaySettlement.OFFLINE_TRANSFER,
            "prepaid",
        ),
    ],
    ids=["card to cash", "locker to cash", "locker to transfer"],
)
def test_the_locker_shipment_of_an_order_that_moved_to_acs(was, to, mode):
    """It stays on the order. No locker takes cash, so it is left as it is
    then; otherwise it follows, or an order that goes back to BOX NOW after a
    transfer would be asked for the money again."""
    order = _changed("boxnow", ShippingKind.PICKUP_POINT, was)
    Order.objects.filter(pk=order.pk).update(
        shipping_provider=ShippingProvider.objects.get(code="acs"),
        shipping_kind=ShippingKind.HOME_DELIVERY,
    )
    new = PayWayFactory(settlement=to, provider_code="offline")

    with patch.object(ShippingService, "dispatch_create_shipment_task"):
        change_pay_way(order.pk, new.pk, by="staff@example.com")

    assert Order.objects.get(pk=order.pk).pay_way_id == new.pk
    assert BoxNowShipment.objects.get(order=order).payment_mode == mode


@pytest.mark.usefixtures("boxnow_configured_tenant")
@pytest.mark.parametrize(
    ("courier", "kind", "was"),
    [
        ("acs", ShippingKind.HOME_DELIVERY, PaySettlement.COURIER_CASH),
        ("boxnow", ShippingKind.PICKUP_POINT, PaySettlement.CARRIER_TERMINAL),
    ],
)
def test_changed_to_an_online_payment(courier, kind, was):
    """No voucher until it is paid, and then it collects nothing."""
    order = _changed(courier, kind, was, asked_before=True)
    with (
        patch.object(ShippingService, "dispatch_create_shipment_task"),
        patch(
            "order.payments.viva_provider.VivaWalletPaymentProvider"
            ".is_configured_for_tenant",
            return_value=True,
        ),
    ):
        change_pay_way(
            order.pk,
            PayWayFactory.create_online_payment("viva_wallet").pk,
            by="staff@example.com",
        )

    if courier == "acs":
        shipment = AcsShipment.objects.get(order=order)
        assert (shipment.cod_amount.amount, shipment.delivery_products) == (
            0,
            "",
        )
    else:
        shipment = BoxNowShipment.objects.get(order=order)
        assert (
            shipment.amount_to_be_collected.amount,
            shipment.payment_mode,
        ) == (0, "prepaid")
