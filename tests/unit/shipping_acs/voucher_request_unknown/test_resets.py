"""Resetting a shipment, and a request again, while a mint is in flight."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from django.utils import timezone

from order.enum.status import OrderStatus
from order.models.order import Order
from shipping_acs.admin.shipment import AcsShipmentAdmin, voucher_check_message
from shipping_acs.attention import voucher_requests_unknown
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsVoucherRequestUnknownError,
    AcsVoucherResolutionError,
)
from shipping_acs.models import AcsShipment, AcsUnrecognisedVoucher
from shipping_acs.models.unrecognised_voucher import (
    AcsUnrecognisedVoucherResolution,
)
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.minting import AcsVoucherMinting
from shipping_acs.services.unrecognised import AcsUnrecognisedVouchers
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from tests.unit.shipping_acs.voucher_request_unknown import support

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestResetForRemint:
    """Review of #626, finding 1: a reset never leaves a shipment in a
    state no action can leave."""

    def test_a_reset_of_a_real_voucher_clears_a_stale_flag(self, acs, sent):
        shipment = support.new_shipment()
        AcsShipment.objects.filter(pk=shipment.pk).update(
            voucher_no=support.V1,
            shipment_state=AcsShipmentState.CANCELED,
            voucher_request_unknown_at=timezone.now(),
        )

        AcsVoucherRepairs.reset_shipment_for_remint(shipment)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None
        assert shipment.voucher_request_unknown_at is None

    def test_a_reset_while_the_lost_request_is_unresolved_keeps_it(
        self, acs, sent
    ):
        """Canceled before staff resolved the lost request: ACS may still
        hold that voucher, so the flag stays and both resolutions still
        work."""
        shipment = support.unknown_shipment(acs)
        AcsShipment.objects.filter(pk=shipment.pk).update(
            shipment_state=AcsShipmentState.CANCELED
        )

        AcsVoucherRepairs.reset_shipment_for_remint(shipment)

        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is not None
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": support.as_acs_prints_it(shipment.order),
        }
        AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)
        shipment.refresh_from_db()
        assert shipment.voucher_no == support.V1


class TestAResetWhileAMintIsInFlight:
    """Cold review of #634: the shipment was canceled while a mint was out
    (no voucher yet), then staff press "Issue ACS voucher now", which
    resets it for a re-mint. Dropping the live claim would make the first
    mint's good answer stale (deleted at ACS), and if ACS then refused the
    re-mint the order would have no voucher. So the reset refuses while a
    claim is live, and turns an expired one into the unknown state."""

    def test_a_reset_is_refused_while_the_mint_is_in_flight(
        self, acs, sent, monkeypatch
    ):
        acs.first_error = None
        shipment = support.new_shipment()
        refused = []

        def answer(self, params, *, request_id):
            support.Acs.creates.append(params)
            AcsShipment.objects.filter(pk=shipment.pk).update(
                shipment_state=AcsShipmentState.CANCELED
            )
            try:
                AcsVoucherRepairs.reset_shipment_for_remint(shipment)
            except AcsAPIError as exc:
                refused.append(exc)
            return {"Voucher_No": support.V1, "Error_Message": ""}

        monkeypatch.setattr(support.Acs, "create_voucher", answer)

        AcsVoucherMinting.create_voucher_for_order(shipment.order)

        shipment.refresh_from_db()
        assert len(refused) == 1
        assert shipment.voucher_no == support.V1
        assert acs.deleted == []
        assert len(acs.creates) == 1

    def test_a_reset_records_an_expired_claim_as_unknown_and_refuses(
        self, acs, sent
    ):
        stale = timezone.now() - timedelta(
            seconds=AcsMintClaims._MINT_CLAIM_TTL_SECONDS + 1
        )
        shipment = support.new_shipment(
            metadata={"mint_started_at": stale.isoformat()}
        )
        AcsShipment.objects.filter(pk=shipment.pk).update(
            shipment_state=AcsShipmentState.CANCELED
        )

        with pytest.raises(AcsVoucherRequestUnknownError):
            AcsVoucherRepairs.reset_shipment_for_remint(shipment)

        # The unknown state is true whatever happens to the reset: it is
        # kept, alerted once, and the shipment is NOT reset.
        shipment.refresh_from_db()
        assert shipment.shipment_state == AcsShipmentState.CANCELED
        assert shipment.voucher_request_unknown_at is not None
        assert "mint_started_at" not in shipment.metadata
        assert support.email_types(sent) == ["ops.acs_voucher_request_unknown"]
        assert acs.creates == []

    def test_issue_voucher_now_on_an_expired_claim_queues_nothing(
        self, acs, sent
    ):
        """The admin used to flash "minting a fresh voucher" and queue a
        task the mint then refused. It now shows the guard's guidance."""

        stale = timezone.now() - timedelta(
            seconds=AcsMintClaims._MINT_CLAIM_TTL_SECONDS + 1
        )
        shipment = support.new_shipment(
            metadata={"mint_started_at": stale.isoformat()}
        )
        AcsShipment.objects.filter(pk=shipment.pk).update(
            shipment_state=AcsShipmentState.CANCELED
        )
        request = RequestFactory().post("/", {"_form_submitted": "on"})
        request.user = get_user_model()(
            id=1, username="staff", is_superuser=True
        )

        with (
            patch(
                "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
            ) as dispatched,
            patch("django.contrib.messages.error") as refused,
            patch("django.contrib.messages.info") as told,
        ):
            AcsShipmentAdmin(AcsShipment, AdminSite()).issue_voucher_now(
                request, shipment.pk
            )

        dispatched.assert_not_called()
        told.assert_not_called()
        shipment.refresh_from_db()
        [call] = refused.call_args_list
        assert str(call.args[1]) == str(voucher_check_message(shipment))
        assert shipment.shipment_state == AcsShipmentState.CANCELED
        assert support.email_types(sent) == ["ops.acs_voucher_request_unknown"]


class TestALateWorkerAndARequestAgain:
    """Second review, finding 3: late worker A saves first and pops the
    claim of mint C (a "request again"); a pickup-list run then records
    C's voucher as unrecognised; C's save deletes it at ACS as a
    duplicate, and the row must not stay open with a dead number."""

    def test_the_duplicate_our_mint_deleted_resolves_its_row(
        self, acs, sent, monkeypatch
    ):
        acs.first_error = None
        shipment = support.new_shipment()

        def c_answers_after_a_saved(self, params, *, request_id):
            support.Acs.creates.append(params)
            AcsShipment.objects.filter(pk=shipment.pk).update(
                voucher_no=support.V1,
                shipment_state=AcsShipmentState.NEW,
                metadata={},
            )
            AcsUnrecognisedVouchers._raise_unrecognised_vouchers(
                [support.V2], timezone.localdate()
            )
            return {"Voucher_No": support.V2, "Error_Message": ""}

        monkeypatch.setattr(
            support.Acs, "create_voucher", c_answers_after_a_saved
        )

        AcsVoucherMinting.create_voucher_for_order(shipment.order)

        assert acs.deleted == [support.V2]
        row = AcsUnrecognisedVoucher.objects.get(voucher_no=support.V2)
        assert row.resolution == AcsUnrecognisedVoucherResolution.DELETED
        assert row.resolved_at is not None


class TestAnOrderThatNoLongerNeedsAVoucher:
    """Second review, finding 1: a waiting shipment that is retired, or
    whose order is canceled, stays visible (ACS may hold a billed
    voucher) but blocks nothing and never forces a new mint."""

    @pytest.fixture(params=["retired", "order-canceled"])
    def dead(self, request, acs, sent):

        shipment = support.unknown_shipment(acs)
        if request.param == "retired":
            AcsShipment.objects.filter(pk=shipment.pk).update(
                shipment_state=AcsShipmentState.CANCELED
            )
        else:
            Order.objects.filter(pk=shipment.order_id).update(
                status=OrderStatus.CANCELED
            )
        shipment.refresh_from_db()
        return shipment

    def test_it_stays_counted_until_closed(self, dead):

        assert list(voucher_requests_unknown()) == [dead]

        AcsMintClaims.close_voucher_request(
            dead, user=None, note="Order canceled; nothing at ACS."
        )

        dead.refresh_from_db()
        assert dead.voucher_request_unknown_at is None
        assert not voucher_requests_unknown().exists()
        assert any(
            "nothing at ACS" in note for note in support.notes(dead.order_id)
        )

    def test_it_does_not_block_deleting_a_voucher_matching_no_order(self, dead):
        row = AcsUnrecognisedVoucher.objects.create(
            voucher_no=support.V1,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )

        AcsUnrecognisedVouchers.delete_unrecognised_voucher(
            row, user=None, note=support.DELETE_NOTE
        )

        row.refresh_from_db()
        assert row.resolution == AcsUnrecognisedVoucherResolution.DELETED

    def test_it_is_never_requested_again(self, dead, acs):
        with (
            patch(
                "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
            ) as dispatched,
            pytest.raises(AcsVoucherResolutionError),
        ):
            AcsMintClaims.request_voucher_again(
                dead, user=None, note="x", parcel_here=False
            )

        dispatched.assert_not_called()

    def test_a_voucher_is_not_adopted_onto_it(self, dead, acs):
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": support.as_acs_prints_it(dead.order),
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(dead, support.V1, user=None)

    def test_an_order_still_waiting_cannot_be_closed(self, acs, sent):
        shipment = support.unknown_shipment(acs)

        with pytest.raises(AcsVoucherResolutionError):
            AcsMintClaims.close_voucher_request(shipment, user=None, note="x")


class TestAnExpiredClaimSeenByADelete:
    """Second review, finding 4: a claim past its TTL may belong to a
    worker still waiting on ACS whose answer could be the very voucher
    being deleted. The delete records it as unknown and refuses."""

    def test_the_delete_turns_it_into_a_waiting_order_and_refuses(
        self, acs, sent
    ):
        stale = timezone.now() - timedelta(
            seconds=AcsMintClaims._MINT_CLAIM_TTL_SECONDS + 1
        )
        shipment = support.new_shipment(
            metadata={"mint_started_at": stale.isoformat()}
        )
        row = AcsUnrecognisedVoucher.objects.create(
            voucher_no=support.V1,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )

        with pytest.raises(AcsVoucherResolutionError) as exc_info:
            AcsUnrecognisedVouchers.delete_unrecognised_voucher(
                row, user=None, note=support.DELETE_NOTE
            )

        assert f"#{shipment.order_id}" in str(exc_info.value)
        assert acs.deleted == []
        shipment.refresh_from_db()
        assert shipment.voucher_request_unknown_at is not None
        assert support.email_types(sent) == ["ops.acs_voucher_request_unknown"]
