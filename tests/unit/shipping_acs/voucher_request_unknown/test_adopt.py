"""Adopting the voucher ACS holds for an order of unknown outcome."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from django.utils import timezone

from shipping_acs.admin.shipment import AcsShipmentAdmin
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import AcsVoucherResolutionError
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment, AcsUnrecognisedVoucher
from shipping_acs.models.unrecognised_voucher import (
    AcsUnrecognisedVoucherResolution,
)
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from tests.unit.shipping_acs.voucher_request_unknown import support

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestAdoptTheVoucherAcsHolds:
    def test_adopting_saves_the_voucher_without_a_second_create(
        self, acs, sent
    ):
        shipment = support.unknown_shipment(acs)
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": support.as_acs_prints_it(shipment.order),
        }

        AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        shipment.refresh_from_db()
        assert len(acs.creates) == 1
        assert shipment.voucher_no == support.V1
        assert shipment.shipment_state == AcsShipmentState.NEW
        assert shipment.voucher_request_unknown_at is None
        assert shipment.order.tracking_number == support.V1
        assert any(
            support.V1 in note for note in support.notes(shipment.order_id)
        )

    def test_a_voucher_acs_named_on_a_refused_pickup_list_is_adoptable(
        self, acs, sent
    ):
        """ACS's own statement that it holds the voucher for our account
        (``ACS_Issue_Pickup_List``, p. 14), even where its tracking
        summary has nothing for a voucher that is not on a list yet. It
        says nothing about WHICH order, so staff confirm by hand."""
        shipment = support.unknown_shipment(acs)
        AcsUnrecognisedVoucher.objects.create(
            voucher_no=support.V1,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )

        AcsVoucherRepairs.adopt_voucher(
            shipment,
            support.V1,
            user=None,
            confirmed_by_hand="Portal shows the parcel for this order.",
        )

        row = AcsUnrecognisedVoucher.objects.get(voucher_no=support.V1)
        assert row.resolution == AcsUnrecognisedVoucherResolution.ADOPTED
        assert row.resolved_at is not None
        assert row.shipment_id == shipment.pk

    def test_a_voucher_acs_does_not_know_is_refused(self, acs, sent):
        shipment = support.unknown_shipment(acs)

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None
        assert shipment.voucher_request_unknown_at is not None

    def test_a_voucher_another_shipment_carries_is_refused(self, acs, sent):
        AcsShipmentFactory(voucher_no=support.V1)
        shipment = support.unknown_shipment(acs)
        acs.summaries[support.V1] = {"voucher_no": support.V1}

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

    def test_only_a_request_of_unknown_outcome_can_adopt(self, acs, sent):
        shipment = support.new_shipment()
        acs.summaries[support.V1] = {"voucher_no": support.V1}

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)


class TestAnAdoptedVoucherGetsItsReceipt:
    def test_adopting_issues_the_receipt_before_the_pickup(
        self, acs, sent, django_capture_on_commit_callbacks
    ):
        """An adopted voucher is a live shipment like a minted one: the
        order's first tracking number issues its receipt (#747)."""
        shipment = support.unknown_shipment(acs)
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": support.as_acs_prints_it(shipment.order),
        }

        with (
            patch("order.signals.handlers.receipt_issuable", return_value=True),
            patch("order.signals.handlers.issue_receipt_for_pickup") as issue,
            django_capture_on_commit_callbacks(execute=True),
        ):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        issue.assert_called_once_with(shipment.order_id)


class TestAdoptConfirmsTheVoucherIsThisOrders:
    """Review of #626, finding 2."""

    def test_a_voucher_acs_reports_for_another_recipient_is_refused(
        self, acs, sent
    ):
        shipment = support.unknown_shipment(acs)
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": "ANOTHER PERSON",
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None

    def test_a_voucher_staff_already_deleted_at_acs_is_not_confirmed(
        self, acs, sent
    ):
        shipment = support.unknown_shipment(acs)
        AcsUnrecognisedVoucher.objects.create(
            voucher_no=support.V1,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
            resolved_at=timezone.now(),
            resolution=AcsUnrecognisedVoucherResolution.DELETED,
        )

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

    @pytest.mark.parametrize(
        "metadata",
        [
            pytest.param(
                {"multipart_vouchers": [support.V1]}, id="multipart-child"
            ),
            pytest.param(
                {"previous_vouchers": [support.V1]}, id="previous-voucher"
            ),
        ],
    )
    def test_a_number_another_shipment_carries_in_its_metadata_is_refused(
        self, acs, sent, metadata
    ):
        AcsShipmentFactory(voucher_no="9700000999", metadata=metadata)
        shipment = support.unknown_shipment(acs)
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": support.as_acs_prints_it(shipment.order),
        }

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

    def test_a_concurrent_adopt_of_the_same_number_is_a_refusal_not_a_500(
        self, acs, sent, monkeypatch
    ):
        """The other adopt commits between our pre-check and our lock."""
        rival = support.unknown_shipment(acs)
        acs.creates.clear()  # the next create loses its answer as well
        support.another_request_was_in_flight()
        shipment = support.unknown_shipment(acs)

        def summary_while_the_rival_saves(self, voucher_no):
            AcsShipment.objects.filter(pk=rival.pk).update(
                voucher_no=support.V1, voucher_request_unknown_at=None
            )
            return {
                "voucher_no": support.V1,
                "recipient": support.as_acs_prints_it(shipment.order),
            }

        monkeypatch.setattr(
            support.Acs, "tracking_summary", summary_while_the_rival_saves
        )

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None


class TestAdoptWhenAcsSpellsTheRecipientOtherwise:
    """Second review of #626, finding 2. The manual's tracking examples are
    redacted (p. 19: ``"recipient": "XXXXXXXXXX"``), so ACS's spelling is
    unknown: a mismatch is refused unless staff confirm it by hand."""

    def _masked(self, acs, shipment):
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": "ΠΑΠ*****",
        }

    def test_staff_can_confirm_by_hand_with_a_note(self, acs, sent):
        shipment = support.unknown_shipment(acs)
        self._masked(acs, shipment)

        AcsVoucherRepairs.adopt_voucher(
            shipment,
            support.V1,
            user=None,
            confirmed_by_hand="Same parcel in the ACS portal: address, COD.",
        )

        shipment.refresh_from_db()
        assert shipment.voucher_no == support.V1
        adopted = shipment.metadata["adopted_voucher"]
        assert adopted["confirmed_by"] == "staff"
        assert any(
            "Same parcel in the ACS portal" in note
            for note in support.notes(shipment.order_id)
        )

    def test_a_blank_note_is_not_a_confirmation(self, acs, sent):
        shipment = support.unknown_shipment(acs)
        self._masked(acs, shipment)

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(
                shipment, support.V1, user=None, confirmed_by_hand="  "
            )

    def test_a_number_acs_does_not_know_is_refused_even_by_hand(
        self, acs, sent
    ):
        shipment = support.unknown_shipment(acs)

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(
                shipment, support.V1, user=None, confirmed_by_hand="I am sure."
            )

    def test_the_name_sent_with_the_lost_request_is_what_is_compared(
        self, acs, sent
    ):
        """The order's name may be edited between the request and the
        adopt; ACS holds the name the request carried."""
        shipment = support.unknown_shipment(acs)
        sent_name = support.as_acs_prints_it(shipment.order)
        order = shipment.order
        order.first_name, order.last_name = "Renamed", "Later"
        order.save(update_fields=["first_name", "last_name"])
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": sent_name,
        }

        AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no == support.V1


class TestOnlyAnExactNameIsAnAutomaticYes:
    """Third review of #626: every confirmation but an exact, unambiguous
    recipient match needs a written hand confirmation."""

    def _named(self):
        AcsUnrecognisedVoucher.objects.create(
            voucher_no=support.V1,
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )

    def test_a_number_acs_only_named_on_a_pickup_list_needs_a_hand_note(
        self, acs, sent
    ):
        """Orders A and B both wait; ACS names X (B's). Without a note,
        nothing ties X to A."""
        shipment = support.unknown_shipment(acs)
        self._named()

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

        shipment.refresh_from_db()
        assert shipment.voucher_no is None

    def test_a_summary_without_a_recipient_needs_a_hand_note(self, acs, sent):
        shipment = support.unknown_shipment(acs)
        acs.summaries[support.V1] = {"voucher_no": support.V1}

        with pytest.raises(AcsVoucherResolutionError):
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)

    def test_a_name_another_waiting_order_shares_needs_a_hand_note(
        self, acs, sent
    ):
        """Two waiting orders for the same person: a matching name cannot
        tell which one the voucher is for."""
        shipment = support.unknown_shipment(acs)
        acs.creates.clear()
        support.another_request_was_in_flight()
        twin = support.unknown_shipment(acs)
        for order in (shipment.order, twin.order):
            order.first_name, order.last_name = "Maria", "Papadopoulou"
            order.save(update_fields=["first_name", "last_name"])
        for waiting in (shipment, twin):
            metadata = waiting.metadata
            metadata["last_error"]["request_params"]["Recipient_Name"] = (
                "Maria Papadopoulou"
            )
            AcsShipment.objects.filter(pk=waiting.pk).update(metadata=metadata)
        acs.summaries[support.V1] = {
            "voucher_no": support.V1,
            "recipient": "MARIA PAPADOPOULOU",
        }

        with pytest.raises(AcsVoucherResolutionError) as exc_info:
            AcsVoucherRepairs.adopt_voucher(shipment, support.V1, user=None)
        assert f"#{twin.order_id}" in str(exc_info.value)

        AcsVoucherRepairs.adopt_voucher(
            shipment,
            support.V1,
            user=None,
            confirmed_by_hand="COD and address match.",
        )
        shipment.refresh_from_db()
        assert shipment.metadata["adopted_voucher"]["confirmed_by"] == "staff"


class TestIssueVoucherNowFollowsTheRule:
    """Third review of #626: the admin button points to the action that
    can actually resolve the shipment."""

    def _press(self, shipment):

        request = RequestFactory().post("/", {"_form_submitted": "on"})
        request.user = get_user_model()(
            id=1, username="staff", is_superuser=True
        )
        with (
            patch(
                "shipping_acs.tasks.vouchers.create_acs_voucher_for_order.apply_async"
            ) as dispatched,
            patch("django.contrib.messages.error") as refused,
        ):
            AcsShipmentAdmin(AcsShipment, AdminSite()).issue_voucher_now(
                request, shipment.pk
            )
        dispatched.assert_not_called()
        [call] = refused.call_args_list
        return str(call.args[1])

    def test_a_retired_shipment_is_pointed_to_close(self, acs, sent):
        shipment = support.unknown_shipment(acs)
        AcsShipment.objects.filter(pk=shipment.pk).update(
            shipment_state=AcsShipmentState.CANCELED
        )

        message = self._press(shipment)

        assert "No voucher needed: close" in message
        assert "Adopt" not in message

    def test_a_waiting_order_is_pointed_to_adopt_or_request_again(
        self, acs, sent
    ):
        message = self._press(support.unknown_shipment(acs))

        assert "Adopt ACS voucher" in message
        assert "No voucher needed" not in message
