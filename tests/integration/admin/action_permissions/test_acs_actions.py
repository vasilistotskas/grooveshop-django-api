"""The ACS actions against the real store roles: the COD payout ledger is
the platform's, the shipments are the store staff's to work.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.contrib import messages
from django.urls import reverse
from django.utils import timezone, translation
from djmoney.money import Money

from shipping_acs.exceptions import AcsVoucherResolutionError
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsCodPayout, AcsUnrecognisedVoucher
from tests.integration.admin.action_permissions.support import (
    DIALOG,
    STORE_ROLES,
    signed_in,
)
from tests.utils.staff import (
    store_staff,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def acs_http():
    """ACS at its HTTP layer: every call the admin makes would leave
    through ``requests.Session.post``."""
    response = MagicMock(spec=requests.Response)
    response.status_code = 200
    response.ok = True
    response.text = "{}"
    response.json.return_value = {
        "ACSExecution_HasError": False,
        "ACSOutputResponce": {"ACSValueOutput": [], "ACSTableOutput": {}},
    }
    with patch.object(requests.Session, "post", return_value=response) as post:
        yield post


def _payout() -> AcsCodPayout:
    return AcsCodPayout.objects.create(
        voucher_no="2431665832",
        cod_payment_date=timezone.localdate(),
        cod_amount_total=Money(Decimal("24.97"), "EUR"),
    )


class TestTheAcsPayoutLedgerIsThePlatforms:
    """``AcsCodPayoutAdmin`` is superuser-only. Its two actions were not."""

    @pytest.mark.parametrize("role", STORE_ROLES)
    def test_no_store_role_starts_the_reconciliation(
        self, store, acs_http, role
    ):
        client = signed_in(store_staff(store, role=role))

        response = client.post(
            reverse("admin:shipping_acs_acscodpayout_run_reconciliation"),
            DIALOG,
        )

        assert response.status_code == 403
        assert acs_http.call_count == 0

    @pytest.mark.parametrize("role", STORE_ROLES)
    def test_no_store_role_reconciles_a_payout(self, store, role):
        payout = _payout()
        client = signed_in(store_staff(store, role=role))

        response = client.post(
            reverse(
                "admin:shipping_acs_acscodpayout_mark_reconciled",
                args=[payout.pk],
            ),
            DIALOG | {"note": "Sold at the counter"},
        )

        assert response.status_code == 403
        payout.refresh_from_db()
        assert payout.reconciled_at is None

    def test_a_platform_superuser_starts_the_reconciliation(
        self, store, acs_http
    ):
        client = signed_in(UserAccountFactory(admin=True))

        response = client.post(
            reverse("admin:shipping_acs_acscodpayout_run_reconciliation"),
            DIALOG,
        )

        assert response.status_code == 200
        assert acs_http.call_count == 1

    def test_a_platform_superuser_reconciles_a_payout(self, store):
        payout = _payout()
        superuser = UserAccountFactory(admin=True)

        response = signed_in(superuser).post(
            reverse(
                "admin:shipping_acs_acscodpayout_mark_reconciled",
                args=[payout.pk],
            ),
            DIALOG | {"note": "Sold at the counter"},
        )

        assert response.status_code == 200
        payout.refresh_from_db()
        assert payout.reconciled_by_id == superuser.pk


class TestStoreStaffStillWorkTheirShipments:
    """Every store role holds ``change`` on the shipments it works, so the
    declared permission takes nothing from it."""

    def test_staff_issue_the_pickup_list(self, store, acs_http):
        client = signed_in(store_staff(store))

        response = client.post(
            reverse("admin:shipping_acs_acsshipment_issue_pickup_list_now"),
            DIALOG,
        )

        assert response["HX-Redirect"].endswith("/shipping_acs/acsshipment/")

    @pytest.mark.parametrize(
        "name",
        [
            "adopt_voucher",
            "replace_voucher",
            "request_voucher_again",
            "close_voucher_request",
            "record_cod_received_outside_acs",
            "cancel_voucher_only",
        ],
    )
    def test_staff_open_a_shipment_dialog(self, store, name):
        shipment = AcsShipmentFactory(voucher_no="7000000001")
        client = signed_in(store_staff(store))

        response = client.get(
            reverse(
                f"admin:shipping_acs_acsshipment_{name}", args=[shipment.pk]
            )
        )

        assert response.status_code == 200

    def test_staff_replace_voucher_dialog_success_and_error(self, store):
        shipment = AcsShipmentFactory(voucher_no="7000000010")
        client = signed_in(store_staff(store))
        url = reverse(
            "admin:shipping_acs_acsshipment_replace_voucher",
            args=[shipment.pk],
        )
        replaced = AcsShipmentFactory.build(
            voucher_no="7000000011",
            metadata={"replaced_vouchers": [{"voucher_no": "7000000010"}]},
        )

        with patch(
            "shipping_acs.services.voucher_repairs.AcsVoucherRepairs.replace_voucher",
            return_value=replaced,
        ) as replace:
            response = client.post(
                url,
                DIALOG
                | {
                    "voucher_no": "7000000011",
                    "confirmed_by_hand": "Portal check",
                },
            )

        assert response.status_code == 200
        assert response["HX-Redirect"].endswith(
            f"/shipping_acs/acsshipment/{shipment.pk}/change/"
        )
        replace.assert_called_once()
        assert replace.call_args.args[1] == "7000000011"
        assert replace.call_args.kwargs["confirmed_by_hand"] == "Portal check"
        success_msgs = [
            (m.level, str(m))
            for m in messages.get_messages(response.wsgi_request)
        ]
        with translation.override(response.wsgi_request.LANGUAGE_CODE):
            expected_success = translation.gettext(
                "Voucher %(old)s replaced with %(new)s."
            ) % {"old": "7000000010", "new": "7000000011"}
        assert success_msgs == [(messages.SUCCESS, expected_success)]

        with patch(
            "shipping_acs.services.voucher_repairs.AcsVoucherRepairs.replace_voucher",
            side_effect=AcsVoucherResolutionError("Refused by rule"),
        ):
            error_response = client.post(
                url,
                DIALOG | {"voucher_no": "7000000011", "confirmed_by_hand": ""},
            )

        assert error_response.status_code == 200
        assert error_response["HX-Redirect"].endswith(
            f"/shipping_acs/acsshipment/{shipment.pk}/change/"
        )
        error_msgs = [
            (m.level, str(m))
            for m in messages.get_messages(error_response.wsgi_request)
        ]
        assert error_msgs[-1] == (messages.ERROR, "Refused by rule")

    def test_staff_retire_a_shipment(self, store):
        shipment = AcsShipmentFactory(voucher_no="7000000002")
        client = signed_in(store_staff(store))

        client.post(
            reverse("admin:shipping_acs_acsshipment_changelist"),
            {"action": "retire_shipments", "_selected_action": [shipment.pk]},
        )

        shipment.refresh_from_db()
        assert shipment.shipment_state == "canceled"

    def test_staff_mark_an_unrecognised_voucher_checked(self, store):
        voucher = AcsUnrecognisedVoucher.objects.create(
            voucher_no="7000000003",
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )
        client = signed_in(store_staff(store))

        response = client.post(
            reverse(
                "admin:shipping_acs_acsunrecognisedvoucher_mark_checked",
                args=[voucher.pk],
            ),
            DIALOG | {"note": "Made in the ACS portal"},
        )

        assert response.status_code == 200
        voucher.refresh_from_db()
        assert voucher.resolved_at is not None


@pytest.mark.parametrize("role", STORE_ROLES)
def test_every_store_role_holds_change_on_the_shipments(store, role):
    """Why the shipment actions were never open to a view-only role: no
    store role is one. The open door of #646 was the payout ledger."""
    assert store_staff(store, role=role).has_perm(
        "shipping_acs.change_acsshipment"
    )
