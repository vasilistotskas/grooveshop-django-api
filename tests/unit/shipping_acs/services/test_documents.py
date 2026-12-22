"""The ACS label PDFs."""

from __future__ import annotations

import pytest
from extra_settings.models import Setting

from order.enum.status import OrderStatus, PaymentStatus
from shipping_acs import client as acs_client
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import AcsAPIError
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.services.documents import AcsDocuments
from tests.utils.orders import courier_cash_order

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# fetch_label_bytes — the local mirror of ACS-side "printed" state
# ---------------------------------------------------------------------------


class TestFetchLabelBytes:
    @staticmethod
    def _client(monkeypatch, calls):

        class _PrintingClient:
            billing_code = "TEST_BILLING"

            def print_voucher(self, voucher_no, print_type):
                calls.append((voucher_no, print_type))
                return b"%PDF-1.4 label"

        monkeypatch.setattr(acs_client, "AcsClient", _PrintingClient)

    def _shipment(self):

        order = courier_cash_order(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
        )
        return AcsShipmentFactory(
            order=order,
            voucher_no="7227891111",
            shipment_state=AcsShipmentState.NEW,
        )

    def test_stamps_label_printed_at(self, monkeypatch):
        calls: list = []
        self._client(monkeypatch, calls)
        shipment = self._shipment()
        assert shipment.label_printed_at is None

        pdf = AcsDocuments.fetch_label_bytes(shipment, by_store_staff=True)

        assert pdf == b"%PDF-1.4 label"
        assert calls == [("7227891111", 1)]
        shipment.refresh_from_db()
        assert shipment.label_printed_at is not None

    def test_first_print_wins(self, monkeypatch):
        calls: list = []
        self._client(monkeypatch, calls)
        shipment = self._shipment()

        AcsDocuments.fetch_label_bytes(shipment, by_store_staff=True)
        shipment.refresh_from_db()
        first = shipment.label_printed_at

        AcsDocuments.fetch_label_bytes(shipment, by_store_staff=True)
        shipment.refresh_from_db()
        assert shipment.label_printed_at == first

    @pytest.mark.parametrize("cached", [False, True])
    def test_a_single_download_leaves_it_unprinted_when_turned_off(
        self, monkeypatch, cached
    ):
        Setting.objects.update_or_create(
            name="ACS_SINGLE_DOWNLOAD_MARKS_PRINTED",
            defaults={"value_type": Setting.TYPE_BOOL, "value_bool": False},
        )
        calls: list = []
        self._client(monkeypatch, calls)
        shipment = self._shipment()
        if cached:
            AcsDocuments.fetch_label_bytes(shipment, by_store_staff=True)

        pdf = AcsDocuments.fetch_label_bytes(shipment, by_store_staff=True)

        assert pdf == b"%PDF-1.4 label"
        assert calls == [("7227891111", 1)]
        shipment.refresh_from_db()
        assert shipment.label_printed_at is None

    def test_a_customer_download_never_stamps(self, monkeypatch):
        calls: list = []
        self._client(monkeypatch, calls)
        shipment = self._shipment()

        pdf = AcsDocuments.fetch_label_bytes(shipment, by_store_staff=False)

        assert pdf == b"%PDF-1.4 label"
        shipment.refresh_from_db()
        assert shipment.label_printed_at is None

    def test_never_stamps_without_a_voucher(self, monkeypatch):
        calls: list = []
        self._client(monkeypatch, calls)
        shipment = self._shipment()
        shipment.voucher_no = None
        shipment.save(update_fields=["voucher_no"])

        with pytest.raises(AcsAPIError):
            AcsDocuments.fetch_label_bytes(shipment, by_store_staff=True)

        shipment.refresh_from_db()
        assert shipment.label_printed_at is None
        assert calls == []
