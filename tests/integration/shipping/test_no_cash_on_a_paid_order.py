"""A voucher asks for no cash on an order that owes nothing, for either
courier (#1565).

An order that is paid on delivery can be paid before its voucher is made: the
customer pays on a payment page that was open when staff changed the order to
cash. The voucher then asked for the whole amount, and the customer paid twice.
One whose payment went back in full before it left gets no voucher at all: it
would hand the goods over for nothing.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping.exceptions import ShipmentNotNeededError
from shipping.models import ShippingProvider
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_boxnow.enum import BoxNowPaymentMode
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.services.creation import BoxNowShipmentCreation

pytestmark = pytest.mark.django_db

OWED = Money(Decimal("25.50"), "EUR")
NOTHING = Money(0, "EUR")

#: The payment states in which the store keeps a payment and nothing is due.
NOTHING_DUE = [PaymentStatus.COMPLETED, PaymentStatus.PARTIALLY_REFUNDED]


def _order(courier: str, settlement: PaySettlement, payment_status: str):
    return OrderFactory(
        num_order_items=0,
        status=OrderStatus.PROCESSING,
        payment_status=payment_status,
        pay_way=PayWayFactory(settlement=settlement),
        shipping_provider=ShippingProvider.objects.get(code=courier),
        amount_due=OWED,
        tracking_number="",
        shipping_carrier="",
    )


@pytest.fixture
def acs():
    client = MagicMock(billing_code="TEST")
    client.create_voucher.return_value = {
        "Voucher_No": "7227891234",
        "Error_Message": "",
    }
    with patch("shipping_acs.client.AcsClient", return_value=client):
        yield client


@pytest.fixture
def boxnow(boxnow_configured_tenant):
    client = MagicMock()
    client.create_delivery_request.return_value = {
        "id": "42224",
        "parcels": [{"id": "9219709201"}],
    }
    with patch("shipping_boxnow.client.BoxNowClient", return_value=client):
        yield client


def _asked_of_acs(acs, order) -> dict:
    """The voucher request ACS gets for *order*."""
    AcsVoucherMinting.create_voucher_for_order(order)
    return acs.create_voucher.call_args.args[0]


def _asked_of_boxnow(boxnow, order) -> dict:
    """The delivery request BOX NOW gets for *order*."""
    BoxNowShipmentCreation.create_shipment_for_order(order)
    return boxnow.create_delivery_request.call_args.args[0]


class TestAcs:
    @pytest.mark.parametrize("payment_status", NOTHING_DUE)
    @pytest.mark.parametrize(
        "asked_before",
        [NOTHING, OWED],
        ids=["first request", "a first one was refused"],
    )
    def test_an_order_that_owes_nothing(
        self, acs, payment_status, asked_before
    ):
        order = _order("acs", PaySettlement.COURIER_CASH, payment_status)
        AcsShipmentFactory(
            order=order,
            charge_type=AcsChargeType.COD,
            cod_amount=asked_before,
            delivery_products="COD,REC",
        )

        asked = _asked_of_acs(acs, order)

        assert asked["Cod_Ammount"] == "0,00"
        assert "Cod_Payment_Way" not in asked
        assert asked["Acs_Delivery_Products"] == "REC"
        assert AcsShipment.objects.get(order=order).cod_amount == NOTHING

    def test_one_that_is_still_to_be_paid(self, acs):
        order = _order("acs", PaySettlement.COURIER_CASH, PaymentStatus.PENDING)
        AcsShipmentFactory(
            order=order,
            charge_type=AcsChargeType.COD,
            delivery_products="COD",
        )

        asked = _asked_of_acs(acs, order)

        assert asked["Cod_Ammount"] == "25,50"
        assert asked["Acs_Delivery_Products"] == "COD"

    @pytest.mark.parametrize(
        "settlement",
        [PaySettlement.COURIER_CASH, PaySettlement.OFFLINE_TRANSFER],
    )
    def test_one_whose_payment_went_back(self, acs, settlement):
        order = _order("acs", settlement, PaymentStatus.REFUNDED)
        AcsShipmentFactory(order=order, charge_type=AcsChargeType.COD)

        with pytest.raises(ShipmentNotNeededError):
            AcsVoucherMinting.create_voucher_for_order(order)

        acs.create_voucher.assert_not_called()


class TestBoxNow:
    @pytest.mark.parametrize("payment_status", NOTHING_DUE)
    @pytest.mark.parametrize(
        "asked_before",
        [NOTHING, OWED],
        ids=["first request", "a first one was refused"],
    )
    def test_an_order_that_owes_nothing(
        self, boxnow, payment_status, asked_before
    ):
        order = _order("boxnow", PaySettlement.CARRIER_TERMINAL, payment_status)
        shipment = BoxNowShipmentFactory(
            order=order,
            payment_mode=BoxNowPaymentMode.COD,
            amount_to_be_collected=asked_before,
        )

        asked = _asked_of_boxnow(boxnow, order)

        assert asked["paymentMode"] == "prepaid"
        assert asked["amountToBeCollected"] == "0.00"
        # The delivery books what the row says the locker took.
        shipment.refresh_from_db()
        assert shipment.payment_mode == BoxNowPaymentMode.PREPAID
        assert shipment.amount_to_be_collected == NOTHING

    def test_one_that_is_still_to_be_paid(self, boxnow):
        order = _order(
            "boxnow", PaySettlement.CARRIER_TERMINAL, PaymentStatus.PENDING
        )
        BoxNowShipmentFactory(order=order, payment_mode=BoxNowPaymentMode.COD)

        asked = _asked_of_boxnow(boxnow, order)

        assert asked["paymentMode"] == "cod"
        assert asked["amountToBeCollected"] == "25.50"

    @pytest.mark.parametrize(
        "settlement",
        [PaySettlement.CARRIER_TERMINAL, PaySettlement.OFFLINE_TRANSFER],
    )
    def test_one_whose_payment_went_back(self, boxnow, settlement):
        order = _order("boxnow", settlement, PaymentStatus.REFUNDED)
        BoxNowShipmentFactory(order=order)

        with pytest.raises(ShipmentNotNeededError):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        boxnow.create_delivery_request.assert_not_called()
