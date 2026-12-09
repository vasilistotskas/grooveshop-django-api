"""Asking ACS for a voucher: the mint and what it records when it fails."""

from __future__ import annotations

import pytest

from order.enum.status import OrderStatus, PaymentStatus
from shipping_acs import client as acs_client
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsRetryableError,
    AcsVoucherRequestUnknownError,
)
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.services.minting import AcsVoucherMinting
from tests.utils.orders import courier_cash_order

pytestmark = pytest.mark.django_db


class TestCreateVoucherForOrder:
    def test_idempotent_when_voucher_already_set(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        existing = AcsShipmentFactory(order=order, voucher_no="7777")

        result = AcsVoucherMinting.create_voucher_for_order(order)
        assert result.pk == existing.pk
        assert result.voucher_no == "7777"
        assert acs_client_mock.last_create_payload is None

    def test_persists_voucher_no_and_advances_state(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(order=order, item_quantity=1)

        result = AcsVoucherMinting.create_voucher_for_order(order)
        assert result.voucher_no == "7227891234"
        assert result.shipment_state == AcsShipmentState.NEW

    def test_persists_multipart_children_when_quantity_gt_one(
        self, acs_client_mock
    ):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(order=order, item_quantity=3)

        result = AcsVoucherMinting.create_voucher_for_order(order)
        assert result.metadata["multipart_vouchers"] == [
            "8052453001",
            "8052453002",
        ]
        assert acs_client_mock.last_multipart_call == "7227891234"

    def test_writes_tracking_info_on_order(self, acs_client_mock):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(order=order)

        AcsVoucherMinting.create_voucher_for_order(order)
        order.refresh_from_db()
        assert order.tracking_number == "7227891234"
        assert order.shipping_carrier == "acs"

    def test_raises_when_no_voucher_returned(self, monkeypatch):

        class _BadClient:
            billing_code = "X"

            def create_voucher(self, params, *, request_id):
                return {"Voucher_No": "", "Error_Message": "Invalid address."}

        monkeypatch.setattr(acs_client, "AcsClient", _BadClient)
        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        AcsShipmentFactory(order=order)

        with pytest.raises(AcsAPIError) as exc_info:
            AcsVoucherMinting.create_voucher_for_order(order)
        assert "Invalid address" in str(exc_info.value)


# ---------------------------------------------------------------------------
# last_error persistence
# ---------------------------------------------------------------------------


class TestLastErrorPersisted:
    """``_record_last_error`` must capture the failing payload so admins
    can diagnose ACS rejections without re-running the request builder."""

    def test_writes_request_and_error_to_metadata_when_voucher_no_empty(
        self, monkeypatch
    ):

        class _BadClient:
            billing_code = "X"

            def create_voucher(self, params, *, request_id):
                return {
                    "Voucher_No": "",
                    "Error_Message": "ACS:Error fill data error",
                }

        monkeypatch.setattr(acs_client, "AcsClient", _BadClient)
        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(order=order)

        with pytest.raises(AcsAPIError):
            AcsVoucherMinting.create_voucher_for_order(order)

        shipment.refresh_from_db()
        last_error = shipment.metadata.get("last_error")
        assert last_error is not None
        assert "Error fill data error" in last_error["error"]
        assert "Recipient_Zipcode" in last_error["request_params"]
        assert last_error["occurred_at"]
        # mint_started_at must be released so the next retry isn't
        # stuck waiting for the 300s TTL.
        assert "mint_started_at" not in shipment.metadata

    def test_a_request_that_never_reached_acs_releases_the_claim(
        self, monkeypatch
    ):
        """A connection never made (``AcsRetryableError``, not its
        unknown-outcome subclass): nothing reached ACS, so the claim is
        released for the retry."""

        class _UnreachableClient:
            billing_code = "X"

            def create_voucher(self, params, *, request_id):
                raise AcsRetryableError(
                    alias="ACS_Create_Voucher",
                    error_message="ACS connection error: host unreachable",
                )

        monkeypatch.setattr(acs_client, "AcsClient", _UnreachableClient)
        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(order=order)

        with pytest.raises(AcsRetryableError):
            AcsVoucherMinting.create_voucher_for_order(order)

        shipment.refresh_from_db()
        last_error = shipment.metadata.get("last_error")
        assert last_error is not None
        assert "host unreachable" in last_error["error"]
        assert last_error["request_params"]["Billing_Code"] == "X"
        assert "mint_started_at" not in shipment.metadata
        assert shipment.voucher_request_unknown_at is None

    def test_an_error_the_client_does_not_classify_keeps_the_request_unknown(
        self, monkeypatch
    ):
        """Until #622 this test asserted that ANY client error released
        the claim, so the retry sent a second voucher request. An
        exception the client does not classify escaped after the request
        may have left: the error is recorded and the request has an
        unknown outcome."""

        class _ExplodingClient:
            billing_code = "X"

            def create_voucher(self, params, *, request_id):
                raise ConnectionError("ACS host unreachable")

        monkeypatch.setattr(acs_client, "AcsClient", _ExplodingClient)
        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        shipment = AcsShipmentFactory(order=order)

        with pytest.raises(AcsVoucherRequestUnknownError):
            AcsVoucherMinting.create_voucher_for_order(order)

        shipment.refresh_from_db()
        last_error = shipment.metadata.get("last_error")
        assert "ACS host unreachable" in last_error["error"]
        assert last_error["request_params"]["Billing_Code"] == "X"
        assert "mint_started_at" not in shipment.metadata
        assert shipment.voucher_request_unknown_at is not None
