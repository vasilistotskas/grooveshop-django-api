"""A shipment whose order was canceled while BoxNow was asked for a parcel."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
import requests
from django.utils import timezone

from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.shipment_cancel import (
    SHIPMENT_CANCEL_PENDING_FLAG,
    SHIPMENT_CANCEL_UNANSWERED_KEY,
)
from order.models.history import OrderHistory
from pay_way.factories import PayWayFactory
from shipping.models import ShippingProvider
from shipping.services import ShippingService
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
    BoxNowRetryableError,
    BoxNowUnresolvedParcelError,
)
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.services.claims import BoxNowMintClaims, Release
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from shipping_boxnow.tasks import (
    create_boxnow_shipment_for_order,
)
from tests.unit.shipping_boxnow.orphan_parcel.support import (
    _CREATE,
    _LOOKUP,
    _LOOKUPS,
    _P410,
    _after_a_lost_answer,
    _cancel,
    _canceled_order,
    _canceled_while_boxnow_answers,
    _lookup,
    _notes,
    _paid_order,
    _parcel,
    _pending_shipment,
)
from tests.unit.shipping_boxnow.test_client_error_mapping import (
    _response,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("boxnow_configured_tenant"),
]


class TestAParcelCreatedForAShipmentCanceledMeanwhile:
    _CREATED = {"id": "42224", "parcels": [{"id": "9219709201"}]}

    def test_the_delivery_stays_locked_while_the_cancel_is_running(self, http):
        """From the moment the parcel is recorded until BoxNow answers the
        cancel, BoxNow holds a parcel the row calls canceled."""
        order = _paid_order()
        shipment = _pending_shipment(order)
        locked_during_the_cancel = []

        def cancel_answers():
            locked_during_the_cancel.append(
                ShippingService.has_live_voucher(order)
            )
            return _response(200, {})

        http.answer(
            _CREATE,
            _canceled_while_boxnow_answers(
                shipment, _response(200, self._CREATED)
            ),
        )
        http.answer(_cancel("9219709201"), cancel_answers)

        BoxNowShipmentCreation.create_shipment_for_order(order)

        assert locked_during_the_cancel == [True]
        assert not ShippingService.has_live_voucher(order)

    def test_a_worker_that_stopped_before_the_cancel_leaves_it_locked(self):
        """The entry has no outcome and nobody is running its cancel: staff
        release the lock once they have dealt with the parcel."""
        order = _paid_order()
        shipment = _pending_shipment(order)
        type(shipment).objects.filter(pk=shipment.pk).update(
            parcel_state=BoxNowParcelState.CANCELED,
            metadata={
                "minted_after_cancel": [
                    {
                        "parcel_id": "9219709201",
                        "minted_at": "2026-12-18T10:00:00+00:00",
                    }
                ]
            },
        )

        assert ShippingService.has_live_voucher(order)

        assert BoxNowMintClaims.release_delivery_lock(shipment.pk) == Release(
            False, 1, 0
        )
        assert not ShippingService.has_live_voucher(order)
        assert BoxNowMintClaims.release_delivery_lock(shipment.pk) == Release(
            False, 0, 0
        )

    def test_a_second_parcel_keeps_the_delivery_locked_after_the_first_is_canceled(
        self, http
    ):
        """Another worker saved a parcel while this one minted: ours is an
        orphan BoxNow still holds, so cancelling the saved one unlocks
        nothing."""
        order = _paid_order()
        shipment = _pending_shipment(order)

        def another_worker_saved_its_parcel():
            type(shipment).objects.filter(pk=shipment.pk).update(
                parcel_id="1111111111",
                delivery_request_id="41",
                parcel_state=BoxNowParcelState.NEW,
            )
            return _response(200, self._CREATED)

        http.answer(_CREATE, another_worker_saved_its_parcel)

        BoxNowShipmentCreation.create_shipment_for_order(order)

        shipment.refresh_from_db()
        [orphan] = shipment.metadata["orphan_delivery_requests"]
        assert orphan["parcel_id"] == "9219709201"
        type(shipment).objects.filter(pk=shipment.pk).update(
            parcel_state=BoxNowParcelState.CANCELED
        )
        assert ShippingService.has_live_voucher(order)

        assert BoxNowMintClaims.release_delivery_lock(shipment.pk) == Release(
            False, 1, 0
        )
        assert not ShippingService.has_live_voucher(order)

    def _assert_stays_canceled(self, shipment, order):
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id is None
        assert shipment.delivery_request_id is None
        assert shipment.metadata["mint_started_at"] is None
        order.refresh_from_db()
        assert not order.tracking_number

    def test_the_cancel_is_kept_and_the_parcel_canceled_at_boxnow(self, http):
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(
            _CREATE,
            _canceled_while_boxnow_answers(
                shipment, _response(200, self._CREATED)
            ),
        )
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.routes() == [_CREATE, _cancel("9219709201")]
        self._assert_stays_canceled(shipment, order)
        [minted] = shipment.metadata["minted_after_cancel"]
        assert minted["parcel_id"] == "9219709201"
        assert minted["delivery_request_id"] == "42224"
        assert minted["canceled_at_boxnow"]
        assert "orphan_delivery_requests" not in shipment.metadata
        # BoxNow accepted the cancel: nothing is left for staff.
        assert not shipment.metadata.get("staff_check_at")
        assert not ShippingService.has_live_voucher(order)

    def test_a_refund_in_full_meanwhile_cancels_the_parcel_at_boxnow(
        self, http
    ):
        order = _paid_order()
        type(order).objects.filter(pk=order.pk).update(
            pay_way=PayWayFactory.create_online_payment()
        )
        order.refresh_from_db()
        shipment = _pending_shipment(order)

        def refunded_while_boxnow_answers():
            type(order).objects.filter(pk=order.pk).update(
                payment_status=PaymentStatus.REFUNDED
            )
            return _response(200, self._CREATED)

        http.answer(_CREATE, refunded_while_boxnow_answers)
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.routes() == [_CREATE, _cancel("9219709201")]
        self._assert_stays_canceled(shipment, order)
        [minted] = shipment.metadata["minted_after_cancel"]
        assert minted["canceled_at_boxnow"]
        assert any("refunded in full" in note for note in _notes(order))

    def test_a_parcel_boxnow_will_not_cancel_is_recorded_for_ops(self, http):
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(
            _CREATE,
            _canceled_while_boxnow_answers(
                shipment, _response(200, self._CREATED)
            ),
        )
        http.answer(_cancel("9219709201"), _response(503, text="busy"))

        BoxNowShipmentCreation.create_shipment_for_order(order)

        self._assert_stays_canceled(shipment, order)
        [minted] = shipment.metadata["minted_after_cancel"]
        assert "503" in minted["cancel_error"]
        [orphan] = shipment.metadata["orphan_delivery_requests"]
        assert orphan["parcel_id"] == "9219709201"
        assert orphan["delivery_request_id"] == "42224"
        assert "503" in orphan["cancel_error"]
        # BoxNow still holds the parcel of a canceled shipment: the order's
        # delivery stays locked until staff have cancelled it there.
        assert ShippingService.has_live_voucher(order)

        # One parcel, recorded in both lists: released and counted once.
        assert BoxNowMintClaims.release_delivery_lock(shipment.pk) == Release(
            False, 1, 0
        )

        shipment.refresh_from_db()
        assert all(
            entry["staff_resolved_at"]
            for entry in (
                *shipment.metadata["minted_after_cancel"],
                *shipment.metadata["orphan_delivery_requests"],
            )
        )
        assert not ShippingService.has_live_voucher(order)

    def test_a_parcel_taken_over_after_p410_is_canceled_too(self, http):
        order = _paid_order()
        shipment = _after_a_lost_answer(order)
        http.answer(_CREATE, _response(400, _P410))
        http.answer(
            _LOOKUP,
            _canceled_while_boxnow_answers(
                shipment, _lookup(_parcel("9219709201", "new"))
            ),
        )
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.routes() == [_CREATE, *_LOOKUPS, _cancel("9219709201")]
        self._assert_stays_canceled(shipment, order)

    def test_no_reissue_while_that_parcel_is_being_canceled(self, http):
        """A reissue then would take over the parcel being cancelled.

        Its creation answers P410 and the lookup still lists the parcel
        as ``new``, so the new shipment would keep a parcel the pending
        cancel is about to cancel at BoxNow.
        """
        order = _paid_order()
        shipment = _pending_shipment(order)
        reissue: list[BaseException | None] = []

        def reissue_while_boxnow_cancels() -> Any:
            try:
                BoxNowCancellation.reset_shipment_for_reissue(shipment)
            except BoxNowAPIError as exc:
                reissue.append(exc)
            else:
                reissue.append(None)
            return _response(200, {})

        http.answer(
            _CREATE,
            _canceled_while_boxnow_answers(
                shipment, _response(200, self._CREATED)
            ),
        )
        http.answer(_cancel("9219709201"), reissue_while_boxnow_cancels)

        BoxNowShipmentCreation.create_shipment_for_order(order)

        [refused] = reissue
        assert isinstance(refused, BoxNowRetryableError)
        assert "9219709201" in refused.message
        self._assert_stays_canceled(shipment, order)

    @pytest.mark.parametrize(
        ("outcome", "minted_ago"),
        [
            pytest.param(
                {"canceled_at_boxnow": "2026-11-14T00:00:00+00:00"},
                timedelta(0),
                id="canceled-at-boxnow",
            ),
            pytest.param(
                {"staff_resolved_at": "2026-11-14T00:00:00+00:00"},
                timedelta(0),
                id="staff-resolved",
            ),
        ],
    )
    def test_a_reissue_once_that_parcel_is_dealt_with_goes_through(
        self, outcome, minted_ago
    ):
        shipment = _pending_shipment(
            minted_after_cancel=[
                {
                    "delivery_request_id": "42224",
                    "parcel_id": "9219709201",
                    "minted_at": (timezone.now() - minted_ago).isoformat(),
                    **outcome,
                }
            ]
        )
        type(shipment).objects.filter(pk=shipment.pk).update(
            parcel_state=BoxNowParcelState.CANCELED
        )

        BoxNowCancellation.reset_shipment_for_reissue(shipment)

        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION

    @pytest.mark.parametrize(
        ("key", "entry"),
        [
            pytest.param(
                "minted_after_cancel",
                {"cancel_error": "BoxNow API 503"},
                id="cancel-refused",
            ),
            pytest.param(
                "minted_after_cancel",
                {},
                id="no-cancel-running-any-more",
            ),
            pytest.param(
                "orphan_delivery_requests",
                {},
                id="a-second-parcel",
            ),
        ],
    )
    def test_the_reissue_refuses_a_parcel_recorded_since_the_caller_looked(
        self, key, entry
    ):
        """The admin read the shipment with nothing unresolved; the entry
        is recorded before the reset takes the shipment lock. The reset
        judges the locked row, not the instance it was handed."""
        shipment = _pending_shipment()
        type(shipment).objects.filter(pk=shipment.pk).update(
            parcel_state=BoxNowParcelState.CANCELED
        )
        shipment.refresh_from_db()
        assert not BoxNowMintClaims.holds_an_unresolved_parcel(
            shipment.metadata
        )
        recorded = {
            "delivery_request_id": "42224",
            "parcel_id": "9219709201",
            "minted_at": (
                timezone.now()
                - timedelta(
                    seconds=BoxNowMintClaims._MINT_CLAIM_TTL_SECONDS + 1
                )
            ).isoformat(),
            **entry,
        }
        type(shipment).objects.filter(pk=shipment.pk).update(
            metadata={key: [recorded]}
        )

        with pytest.raises(BoxNowUnresolvedParcelError) as refused:
            BoxNowCancellation.reset_shipment_for_reissue(shipment)

        assert str(shipment.pk) in str(refused.value)
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.metadata == {key: [recorded]}


class TestNoParcelIsCreatedOverAnUnresolvedOne:
    """A creation dispatched before staff were handed an unresolved parcel
    must not mint another beside it."""

    @pytest.mark.parametrize(
        "metadata",
        [
            pytest.param(
                {
                    "orphan_delivery_requests": [
                        {"delivery_request_id": "42224", "parcel_id": "1"}
                    ]
                },
                id="orphan",
            ),
            pytest.param(
                {
                    "minted_after_cancel": [
                        {
                            "delivery_request_id": "42224",
                            "parcel_id": "1",
                            "cancel_error": "BoxNow API 503",
                        }
                    ]
                },
                id="cancel-refused",
            ),
        ],
    )
    def test_the_creation_refuses_with_no_call_to_boxnow(self, http, metadata):
        order = _paid_order()
        shipment = _pending_shipment(order, **metadata)

        with pytest.raises(BoxNowUnresolvedParcelError):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.routes() == []
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        assert shipment.metadata == metadata

    @pytest.mark.assert_english
    def test_the_task_tells_staff_and_does_not_retry(self, http):
        order = _paid_order()
        _pending_shipment(
            order,
            orphan_delivery_requests=[
                {"delivery_request_id": "42224", "parcel_id": "1"}
            ],
        )

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            result = create_boxnow_shipment_for_order.run(order.id)

        assert result["status"] == "unresolved_parcel"
        assert result["order_id"] == order.id
        alert.assert_called_once()
        assert alert.call_args.kwargs["carrier"] == "BoxNow"
        assert "Release" in alert.call_args.kwargs["remedy"]
        assert http.routes() == []


class TestStaffAreToldWhenBoxNowCannotBeAsked:
    """BoxNow giving no answer says nothing about the parcel: the cancel
    stays pending for the sweep to ask again, and staff are told so."""

    def test_a_staff_cancel_goes_through_and_leaves_a_note(self, http):
        order = _paid_order(
            shipping_provider=ShippingProvider.objects.get(code="boxnow"),
            shipping_kind="pickup_point",
        )
        shipment = _after_a_lost_answer(order)
        http.answer(_LOOKUP, _response(503, text="busy"))

        canceled, _ = OrderCancellation.cancel_order(
            order,
            reason="staff",
            refund_payment=False,
            customer_initiated=False,
        )

        assert canceled.status == OrderStatus.CANCELED
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        assert "shipment_cancel" not in canceled.metadata["cancellation"]
        assert canceled.metadata[SHIPMENT_CANCEL_PENDING_FLAG] is True
        unanswered = canceled.metadata[SHIPMENT_CANCEL_UNANSWERED_KEY]
        assert unanswered["attempts"] == 1
        assert "503" in unanswered["last_error"]
        notes = [
            row.new_value["note"]
            for row in OrderHistory.objects.filter(
                order=order, change_type="NOTE"
            )
        ]
        assert any("asked again automatically" in note for note in notes)


class TestACanceledOrderGetsNoLiveParcel:
    """A staff or system order cancel goes on when the courier step is
    refused (a creation of uncertain outcome still settling, one in
    flight), so the order is canceled while its shipment still waits for
    a parcel. The creation must never then leave a live parcel on it."""

    _CREATED = {"id": "42224", "parcels": [{"id": "9219709201"}]}

    def test_a_retry_after_the_order_was_canceled_cancels_instead(self, http):
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(_CREATE, requests.ReadTimeout("read timed out"))
        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        type(order).objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED
        )
        order.refresh_from_db()
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.routes() == [_CREATE, *_LOOKUPS, _cancel("9219709201")]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        order.refresh_from_db()
        assert not order.tracking_number

    def test_a_retry_while_it_settles_creates_nothing(self, http):
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(_CREATE, requests.ReadTimeout("read timed out"))
        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        type(order).objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED
        )
        order.refresh_from_db()
        http.answer(_LOOKUP, _lookup())

        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.routes() == [_CREATE, *_LOOKUPS]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        assert shipment.parcel_id is None

    def test_a_parcel_created_while_the_order_was_canceled_is_canceled(
        self, http
    ):
        order = _paid_order()
        shipment = _pending_shipment(order)

        def cancel_the_order_while_boxnow_answers() -> Any:
            type(order).objects.filter(pk=order.pk).update(
                status=OrderStatus.CANCELED
            )
            return _response(200, self._CREATED)

        http.answer(_CREATE, cancel_the_order_while_boxnow_answers)
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.routes() == [_CREATE, _cancel("9219709201")]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id is None
        [minted] = shipment.metadata["minted_after_cancel"]
        assert minted["parcel_id"] == "9219709201"
        assert minted["canceled_at_boxnow"]
        order.refresh_from_db()
        assert not order.tracking_number


class TestTheCreationTaskOnACanceledOrder:
    """The task names a canceled order's outcome as a cancel, never as a
    created parcel nor as a creation to retry from the admin."""

    def test_a_parcel_canceled_instead_is_not_reported_as_created(self, http):
        order = _canceled_order()
        _after_a_lost_answer(order)
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))
        http.answer(_cancel("9219709201"), _response(200, {}))

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            result = create_boxnow_shipment_for_order.run(order.id)

        assert result["status"] == "order_canceled"
        alert.assert_not_called()

    def test_a_cancel_boxnow_refuses_is_not_a_creation_alert(self, http):
        order = _canceled_order()
        _after_a_lost_answer(order)
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "in-transit")))

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            result = create_boxnow_shipment_for_order.run(order.id)

        assert result["status"] == "boxnow_cancel_refused"
        alert.assert_not_called()
        assert any("did not cancel" in note for note in _notes(order))
