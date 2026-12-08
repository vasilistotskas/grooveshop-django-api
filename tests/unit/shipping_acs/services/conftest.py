"""Fixtures the ACS service tests share."""

from __future__ import annotations

import pytest

from shipping_acs import client as acs_client
from shipping_acs.models import AcsShipment


@pytest.fixture
def acs_client_mock(monkeypatch):
    """Patch shipping_acs.client.AcsClient so no real HTTP fires."""

    class _DummyClient:
        billing_code = "TEST_BILLING"
        last_create_payload: dict | None = None
        last_multipart_call: str | None = None
        last_delete_call: str | None = None

        def create_voucher(self, params, *, request_id):
            _DummyClient.last_create_payload = params
            return {"Voucher_No": "7227891234", "Error_Message": ""}

        def get_multipart_vouchers(self, voucher_no):
            _DummyClient.last_multipart_call = voucher_no
            return ["8052453001", "8052453002"]

        def delete_voucher(self, voucher_no):
            _DummyClient.last_delete_call = voucher_no

        def issue_pickup_list(self, *, pickup_date):
            return {
                "PickupList_No": "9999000111",
                "Unprinted_Found": 0,
                "Error_Message": "",
            }

        def get_pickup_lists(self, *, pickup_date):
            return []

        def get_pickup_list_vouchers(self, *, pickup_list_no, pickup_date):

            return list(
                AcsShipment.objects.filter(
                    voucher_no__isnull=False, pickup_list__isnull=True
                ).values_list("voucher_no", flat=True)
            )

        def tracking_summary(self, voucher_no):
            return {
                "delivery_flag": 0,
                "returned_flag": 0,
                "shipment_status": 4,
            }

        def tracking_details(self, voucher_no):
            return [
                {
                    "checkpoint_date_time": "2025-09-13T14:39:15",
                    "checkpoint_action": "ΕΠΙΤΥΧΗΣ ΦΟΡΤΩΣΗ",
                    "checkpoint_location": "ΑΘΗΝΑ",
                    "checkpoint_notes": "",
                }
            ]

    monkeypatch.setattr(acs_client, "AcsClient", _DummyClient)
    return _DummyClient
