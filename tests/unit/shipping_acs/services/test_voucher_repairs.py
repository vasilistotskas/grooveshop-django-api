"""Cancelling a voucher and resetting a shipment for a new one."""

from __future__ import annotations

import pytest

from order.enum.status import OrderStatus, PaymentStatus
from shipping.interfaces import get_provider
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import AcsAPIError
from shipping_acs.factories import AcsPickupListFactory, AcsShipmentFactory
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from tests.utils.orders import courier_cash_order

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# cancel_voucher
# ---------------------------------------------------------------------------


class TestCancelVoucher:
    def test_blocks_when_pickup_list_already_issued(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        pickup = AcsPickupListFactory()
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
            pickup_list=pickup,
        )

        with pytest.raises(AcsAPIError):
            AcsVoucherRepairs.cancel_voucher(
                shipment, reason="customer changed mind"
            )

    def test_calls_delete_when_eligible(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
        )

        AcsVoucherRepairs.cancel_voucher(shipment)
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.CANCELED
        assert acs_client_mock.last_delete_call == "7227891234"

    def test_idempotent_for_already_canceled(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.CANCELED,
        )
        AcsVoucherRepairs.cancel_voucher(shipment)
        assert acs_client_mock.last_delete_call is None  # no-op


class TestCanCancelVoucher:
    """The one local rule ``cancel_voucher`` applies before it calls ACS and
    the order's ``canBeCanceled`` reads."""

    def test_true_until_the_voucher_is_on_a_pickup_list(self):
        shipment = AcsShipmentFactory(
            with_voucher=True, shipment_state=AcsShipmentState.NEW
        )
        assert AcsVoucherRepairs.can_cancel_voucher(shipment) is True

        shipment.pickup_list = AcsPickupListFactory()
        assert AcsVoucherRepairs.can_cancel_voucher(shipment) is False

    def test_a_canceled_voucher_has_nothing_left_to_refuse(self):
        shipment = AcsShipmentFactory(
            with_voucher=True,
            shipment_state=AcsShipmentState.CANCELED,
            pickup_list=AcsPickupListFactory(),
        )
        assert AcsVoucherRepairs.can_cancel_voucher(shipment) is True

    def test_the_carrier_adapter_answers_with_the_same_rule(self):

        shipment = AcsShipmentFactory(
            with_voucher=True, pickup_list=AcsPickupListFactory()
        )
        assert get_provider("acs").can_cancel_shipment(shipment) is False


class TestResetShipmentForRemint:
    def test_reset_clears_voucher_and_preserves_history(self):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.CANCELED,
        )

        AcsVoucherRepairs.reset_shipment_for_remint(shipment)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None
        assert shipment.shipment_state == AcsShipmentState.PENDING_CREATION
        assert shipment.metadata["previous_vouchers"] == ["7227891234"]

    def test_reset_refuses_non_canceled(self):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="7227891234",
            shipment_state=AcsShipmentState.NEW,
        )

        with pytest.raises(AcsAPIError):
            AcsVoucherRepairs.reset_shipment_for_remint(shipment)

        shipment.refresh_from_db()
        assert shipment.voucher_no == "7227891234"

    def test_reset_then_create_voucher_mints_fresh(self, acs_client_mock):
        # End-to-end: after reset, create_voucher_for_order no longer
        # short-circuits on the stale voucher — it mints a fresh one,
        # closing the cancel dead-end.

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(
            order=order,
            voucher_no="OLD00000",
            shipment_state=AcsShipmentState.CANCELED,
        )

        AcsVoucherRepairs.reset_shipment_for_remint(shipment)
        result = AcsVoucherMinting.create_voucher_for_order(order)

        assert result.voucher_no == "7227891234"
        assert result.shipment_state != AcsShipmentState.CANCELED
