"""A creation whose answer was lost, and a cancel with no parcel number (#606)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from django.core import cache as django_cache
from django.utils import timezone
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.enum.payment_mode import BoxNowPaymentMode
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
    BoxNowRetryableError,
)
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.cancellation import BoxNowCancellation
from shipping_boxnow.services.claims import BoxNowMintClaims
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
    _lookup,
    _page,
    _paid_order,
    _parcel,
    _pending_shipment,
)
from tests.unit.shipping_boxnow.test_client_error_mapping import (
    _response,
    _token,
)
from tests.utils.orders import carrier_terminal_order

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("boxnow_configured_tenant"),
]


class TestACreationWhoseAnswerWasLost:
    def test_the_retry_takes_over_the_parcel_boxnow_already_holds(self, http):
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(
            _CREATE,
            requests.ReadTimeout("read timed out"),
            _response(400, _P410),
        )
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))

        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        shipment.refresh_from_db()
        assert shipment.parcel_id is None

        BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.routes() == [_CREATE, _CREATE, *_LOOKUPS]
        assert [params for *_, params in http.calls[2:]] == [
            {"orderNumber": str(order.id), "paymentMode": mode}
            for mode in BoxNowPaymentMode.values
        ]
        shipment.refresh_from_db()
        assert shipment.parcel_id == "9219709201"
        assert shipment.parcel_state == BoxNowParcelState.NEW
        assert shipment.metadata["mint_started_at"] is None
        assert shipment.metadata["last_error"] is None
        assert shipment.metadata["adopted_parcel"]["parcel_id"] == (
            "9219709201"
        )
        order.refresh_from_db()
        assert order.tracking_number == "9219709201"
        assert order.shipping_carrier == "boxnow"

    def test_the_task_reports_success_and_alerts_nobody(self, http):
        order = _paid_order()
        _after_a_lost_answer(order)
        http.answer(_CREATE, _response(400, _P410))
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            # ``run``: the body, under the tenant this test bound
            # (``TenantTask.__call__`` would look up a Tenant row).
            result = create_boxnow_shipment_for_order.run(order.id)

        assert result["status"] == "ok"
        assert result["parcel_id"] == "9219709201"
        alert.assert_not_called()

    def test_a_parcel_taken_over_is_not_created_again(self, http):
        order = _paid_order()
        _after_a_lost_answer(order)
        http.answer(_CREATE, _response(400, _P410))
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))
        BoxNowShipmentCreation.create_shipment_for_order(order)

        BoxNowShipmentCreation.create_shipment_for_order(order)

        assert http.routes() == [_CREATE, *_LOOKUPS]

    @pytest.mark.parametrize(
        "parcels",
        [
            pytest.param([], id="boxnow-lists-none"),
            pytest.param(
                [_parcel("9219709201", "canceled")], id="only-a-canceled-one"
            ),
            pytest.param(
                [_parcel("9219709201", "in-transit")], id="one-past-new"
            ),
            pytest.param(
                [_parcel("9219709201", "new"), _parcel("9219709202", "new")],
                id="two-live-ones",
            ),
            pytest.param(
                [_parcel("9219709201", "new", cancelationRequested=True)],
                id="one-whose-cancel-was-asked",
            ),
        ],
    )
    def test_a_conflict_with_no_one_parcel_to_take_over_is_refused(
        self, http, parcels
    ):
        order = _paid_order()
        shipment = _after_a_lost_answer(order)
        http.answer(_CREATE, _response(400, _P410))
        http.answer(_LOOKUP, _lookup(*parcels))

        with pytest.raises(BoxNowAPIError) as raised:
            BoxNowShipmentCreation.create_shipment_for_order(order)

        assert raised.value.code == "P410"
        assert not isinstance(raised.value, BoxNowRetryableError)
        shipment.refresh_from_db()
        assert shipment.parcel_id is None
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        assert shipment.metadata["mint_started_at"] is None
        assert shipment.metadata["last_error"]["code"] == "P410"

    @pytest.mark.parametrize(
        ("delivery_request", "named"),
        [
            pytest.param(
                {"destination": {"locationId": "apm-0001"}},
                "apm-0001",
                id="another-locker",
            ),
            pytest.param(
                {
                    "paymentMode": BoxNowPaymentMode.COD,
                    "amountToBeCollected": "25.50",
                },
                "cod",
                id="cash-on-delivery",
            ),
            pytest.param(
                {"destination": {}}, "locationId None", id="no-locker-listed"
            ),
        ],
    )
    def test_a_parcel_created_for_other_terms_is_not_taken_over(
        self, http, delivery_request, named
    ):
        """Staff changed the locker (or the payment) and dispatched again.

        BoxNow's parcel still goes where the first request sent it, so
        taking it over would show the new locker on a parcel bound for
        the old one.
        """
        order = _paid_order()
        shipment = _after_a_lost_answer(order)
        http.answer(_CREATE, _response(400, _P410))
        http.answer(
            _LOOKUP,
            _lookup(
                _parcel("9219709201", "new", delivery_request=delivery_request)
            ),
        )

        with pytest.raises(BoxNowAPIError) as raised:
            BoxNowShipmentCreation.create_shipment_for_order(order)

        assert raised.value.code == "P410"
        assert "9219709201" in raised.value.message
        assert named in raised.value.message
        shipment.refresh_from_db()
        assert shipment.parcel_id is None
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        assert shipment.metadata["last_error"]["code"] == "P410"
        order.refresh_from_db()
        assert not order.tracking_number

    def test_a_cod_parcel_with_the_same_terms_is_taken_over(self, http):
        order = carrier_terminal_order(
            payment_status=PaymentStatus.PENDING,
            amount_due=Money("25.50", "EUR"),
            tracking_number="",
        )
        shipment = _after_a_lost_answer(order)
        shipment.payment_mode = BoxNowPaymentMode.COD
        shipment.amount_to_be_collected = Money("25.50", "EUR")
        shipment.save()
        http.answer(_CREATE, _response(400, _P410))
        http.answer(
            _LOOKUP,
            _lookup(
                _parcel(
                    "9219709201",
                    "new",
                    delivery_request={
                        "paymentMode": BoxNowPaymentMode.COD,
                        "amountToBeCollected": "25.5",
                    },
                )
            ),
        )

        BoxNowShipmentCreation.create_shipment_for_order(order)

        shipment.refresh_from_db()
        assert shipment.parcel_id == "9219709201"

    def test_a_lookup_that_fails_leaves_the_retry_to_celery(self, http):
        order = _paid_order()
        shipment = _after_a_lost_answer(order)
        http.answer(_CREATE, _response(400, _P410))
        http.answer(_LOOKUP, requests.ReadTimeout("read timed out"))

        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        shipment.refresh_from_db()
        assert shipment.parcel_id is None
        assert shipment.metadata["mint_started_at"] is None

    def test_an_unreadable_lookup_is_refused_not_read_as_empty(self, http):
        order = _paid_order()
        shipment = _after_a_lost_answer(order)
        http.answer(_CREATE, _response(400, _P410))
        http.answer(_LOOKUP, _response(200, text="<html>maintenance</html>"))

        with pytest.raises(BoxNowAPIError) as raised:
            BoxNowShipmentCreation.create_shipment_for_order(order)

        assert not isinstance(raised.value, BoxNowRetryableError)
        shipment.refresh_from_db()
        assert shipment.parcel_id is None


class TestCancellingAShipmentWithNoParcelNumber:
    def test_a_parcel_boxnow_holds_is_canceled_there(self, http):
        shipment = _after_a_lost_answer()
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert http.routes() == [*_LOOKUPS, _cancel("9219709201")]
        assert [params for *_, params in http.calls[:2]] == [
            {"orderNumber": str(shipment.order_id), "paymentMode": mode}
            for mode in BoxNowPaymentMode.values
        ]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id == "9219709201"
        assert shipment.cancel_requested_at is not None
        [entry] = shipment.metadata["cancellations"]
        assert entry["reason"] == "customer"

    def test_a_canceled_parcel_beside_the_live_one_is_left_alone(self, http):
        shipment = _after_a_lost_answer()
        http.answer(
            _LOOKUP,
            _lookup(
                _parcel("9219709200", "canceled"),
                _parcel("9219709201", "new"),
            ),
        )
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert http.routes() == [*_LOOKUPS, _cancel("9219709201")]

    def test_a_cash_on_delivery_parcel_is_found_and_canceled(self, http):
        """``paymentMode`` defaults to ``prepaid`` in the lookup.

        API Manual v7.2, §6.5.3: "paymentMode ... Available values:
        prepaid, cod. Default value: prepaid"; partner-api-1.68.yaml,
        ``PaymentMode``: ``default: prepaid``. A lookup that names no mode
        never sees a COD parcel.
        """
        shipment = _after_a_lost_answer()
        http.answer(
            _LOOKUP,
            _lookup(
                _parcel(
                    "9219709201",
                    "new",
                    delivery_request={"paymentMode": BoxNowPaymentMode.COD},
                )
            ),
        )
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert http.routes() == [*_LOOKUPS, _cancel("9219709201")]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id == "9219709201"

    def test_a_parcel_on_a_later_page_is_found_and_canceled(self, http):
        """``pagination.next``: "Token to use to get to the next page"."""
        shipment = _after_a_lost_answer()
        http.answer(
            _LOOKUP,
            _page(_parcel("9219709200", "canceled"), next_token="page-2"),
            _page(_parcel("9219709201", "new")),
            _page(),
        )
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert http.routes() == [*_LOOKUPS, _LOOKUP, _cancel("9219709201")]
        assert http.calls[1][2]["pageToken"] == "page-2"
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id == "9219709201"

    def test_a_shipment_reset_for_reissue_meanwhile_is_left_as_it_is(
        self, http
    ):
        """A reset that lands while BoxNow is asked keeps its pending row.

        Another cancel recorded the shipment and staff reset it for a new
        parcel while this cancel was asking BoxNow. Writing the parcel it
        found and CANCELED would undo the reset, and the queued creation
        would then return the dead parcel instead of a new one.
        """
        shipment = _after_a_lost_answer()

        def reset_meanwhile():
            BoxNowShipment.objects.filter(pk=shipment.pk).update(
                parcel_state=BoxNowParcelState.CANCELED,
                cancel_requested_at=timezone.now(),
            )
            BoxNowCancellation.reset_shipment_for_reissue(
                BoxNowShipment.objects.get(pk=shipment.pk)
            )
            return _response(200, {})

        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))
        http.answer(_cancel("9219709201"), reset_meanwhile)

        with pytest.raises(BoxNowRetryableError):
            BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        assert shipment.parcel_id is None

    def test_a_parcel_whose_cancel_was_only_requested_is_canceled(self, http):
        """``cancelationRequested`` is not ``canceled``.

        partner-api-1.68.yaml: "True if you or system administrator had
        requested parcel cancelation". The state still reads ``new``, so
        the parcel is cancelled by id ("Canceling a canceled parcel has no
        effect", §3.7) rather than taken for gone.
        """
        shipment = _after_a_lost_answer()
        http.answer(
            _LOOKUP,
            _lookup(_parcel("9219709201", "new", cancelationRequested=True)),
        )
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert http.routes() == [*_LOOKUPS, _cancel("9219709201")]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id == "9219709201"

    @pytest.mark.parametrize(
        "parcels",
        [
            pytest.param([], id="none"),
            pytest.param(
                [_parcel("9219709201", "canceled")], id="only-a-canceled-one"
            ),
        ],
    )
    def test_nothing_live_at_boxnow_cancels_locally(self, http, parcels):
        shipment = _after_a_lost_answer()
        http.answer(_LOOKUP, _lookup(*parcels))

        BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert http.routes() == _LOOKUPS
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id is None

    @pytest.mark.parametrize(
        ("answer", "retryable"),
        [
            pytest.param(
                requests.ReadTimeout("read timed out"), True, id="timeout"
            ),
            pytest.param(_response(503, text="busy"), True, id="5xx"),
            pytest.param(
                _response(400, {"code": "P400", "message": "bad"}),
                False,
                id="4xx",
            ),
            pytest.param(
                _response(200, text="<html>maintenance</html>"),
                False,
                id="unreadable",
            ),
        ],
    )
    def test_a_lookup_that_fails_refuses_the_cancel(
        self, http, answer, retryable
    ):
        shipment = _after_a_lost_answer()
        http.answer(_LOOKUP, answer)

        with pytest.raises(BoxNowAPIError) as raised:
            BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert isinstance(raised.value, BoxNowRetryableError) is retryable
        assert http.routes() == [_LOOKUP]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        assert shipment.cancel_requested_at is None

    @pytest.mark.parametrize(
        "parcels",
        [
            pytest.param(
                [_parcel("9219709201", "in-transit")], id="one-past-new"
            ),
            pytest.param(
                [_parcel("9219709201", "new"), _parcel("9219709202", "new")],
                id="two-live-ones",
            ),
            pytest.param(
                [
                    _parcel(
                        "9219709201", "in-transit", cancelationRequested=True
                    )
                ],
                id="one-past-new-whose-cancel-was-requested",
            ),
        ],
    )
    def test_a_parcel_boxnow_will_not_cancel_is_refused(self, http, parcels):
        shipment = _after_a_lost_answer()
        http.answer(_LOOKUP, _lookup(*parcels))

        with pytest.raises(BoxNowAPIError) as raised:
            BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert not isinstance(raised.value, BoxNowRetryableError)
        assert http.routes() == _LOOKUPS
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION

    def test_a_creation_in_flight_refuses_without_asking(self, http):
        shipment = _pending_shipment(mint_started_at=timezone.now().isoformat())

        with pytest.raises(BoxNowRetryableError):
            BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert http.calls == []
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION

    def test_a_shipment_never_sent_cancels_with_no_call(self, http):
        order = OrderFactory(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        shipment = _pending_shipment(order)

        BoxNowCancellation.cancel_shipment(shipment, reason="unpaid")

        assert http.calls == []
        http.post.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED


class TestACancelAfterACreationOfUncertainOutcome:
    """#690: a creation that timed out may have made a parcel BoxNow does
    not list yet. Until ``BOXNOW_CREATION_SETTLE_SECONDS`` have passed, an
    empty lookup by ``orderNumber`` is not proof that none exists."""

    def test_an_empty_lookup_refuses_the_cancel_while_it_is_fresh(self, http):
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(_CREATE, requests.ReadTimeout("read timed out"))
        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        http.answer(_LOOKUP, _lookup())

        with pytest.raises(BoxNowRetryableError) as raised:
            BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        assert "uncertain outcome" in raised.value.message
        assert http.routes() == [_CREATE, *_LOOKUPS]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        assert shipment.cancel_requested_at is None
        assert "cancellations" not in shipment.metadata

    def test_after_the_settle_time_the_empty_lookup_is_authoritative(
        self, http, settings
    ):
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(_CREATE, _response(503, text="busy"))
        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        stamp = timezone.now() - timedelta(
            seconds=settings.BOXNOW_CREATION_SETTLE_SECONDS + 1
        )
        BoxNowShipment.objects.filter(pk=shipment.pk).update(
            metadata={
                **BoxNowShipment.objects.get(pk=shipment.pk).metadata,
                "creation_uncertain_at": stamp.isoformat(),
            }
        )
        http.answer(_LOOKUP, _lookup())

        BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id is None

    def test_the_settle_time_is_a_setting(self, http, settings):
        settings.BOXNOW_CREATION_SETTLE_SECONDS = 0
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(_CREATE, requests.ReadTimeout("read timed out"))
        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        http.answer(_LOOKUP, _lookup())

        BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED

    def test_a_parcel_listed_meanwhile_is_canceled_at_boxnow(self, http):
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(_CREATE, requests.ReadTimeout("read timed out"))
        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))
        http.answer(_cancel("9219709201"), _response(200, {}))

        BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id == "9219709201"
        assert shipment.metadata["creation_uncertain_at"] is None

    @pytest.mark.parametrize(
        "refusal",
        [
            pytest.param(
                _response(400, {"code": "P401", "message": "Invalid locker"}),
                id="validation",
            ),
            pytest.param(
                _response(403, {"message": "Forbidden"}), id="auth-layer"
            ),
            pytest.param(
                _response(401, {"error": "invalid_client"}), id="token-401"
            ),
        ],
    )
    def test_a_later_refusal_keeps_it(self, http, refusal):
        """A refusal of the retry proves only that the retry created
        nothing: the timed-out request before it may still have, and
        nothing documents that BoxNow checks P410 before an auth or a
        validation answer. Only a parcel saved or found ends it, or the
        settle time."""
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(_CREATE, requests.ReadTimeout("read timed out"))
        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        if refusal.status_code == 401:
            # The token endpoint refusing the store's credentials.
            django_cache.cache.clear()
            http.post.return_value = refusal
        else:
            http.answer(_CREATE, refusal)
        with pytest.raises(BoxNowAPIError) as raised:
            BoxNowShipmentCreation.create_shipment_for_order(order)
        assert not isinstance(raised.value, BoxNowRetryableError)
        http.post.return_value = _token()
        http.answer(_LOOKUP, _lookup())

        with pytest.raises(BoxNowRetryableError):
            BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] is not None
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION

    @pytest.mark.parametrize(
        "lookup",
        [
            pytest.param(_lookup(), id="nothing-listed"),
            # A canceled parcel this shipment never recorded: something
            # it does not know made a request under the orderNumber, so
            # the conflict proves nothing about what else BoxNow holds.
            # Contrast the reissue case below.
            pytest.param(
                _lookup(_parcel("9219709201", "canceled")),
                id="only-an-unrecorded-canceled-one",
            ),
            pytest.param(_response(503, text="busy"), id="lookup-fails"),
        ],
    )
    def test_a_p410_with_no_stamp_stamps_it(self, http, lookup):
        """A worker that died between the POST and phase 3 left no stamp.
        After the claim's TTL the retry gets P410, which proves BoxNow
        holds a request under the orderNumber; a take-over that cannot
        find its parcel leaves the creation uncertain."""
        order = _paid_order()
        stale = timezone.now() - timedelta(
            seconds=BoxNowMintClaims._MINT_CLAIM_TTL_SECONDS + 1
        )
        shipment = _pending_shipment(order, mint_started_at=stale.isoformat())
        http.answer(_CREATE, _response(400, _P410))
        http.answer(_LOOKUP, lookup)
        with pytest.raises(BoxNowAPIError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        http.answer(_LOOKUP, _lookup())

        with pytest.raises(BoxNowRetryableError):
            BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] is not None
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION

    def test_a_reissue_whose_p410_is_its_own_old_parcel_is_not_stamped(
        self, http
    ):
        """After "Create BoxNow parcel now" resets a canceled shipment, a
        new creation gets P410 because the old canceled request still holds
        the orderNumber (the documented reissue case). When that recorded
        parcel is all BoxNow lists, the conflict has a known cause: no
        stamp, so a cancel of the never-created shipment is not blocked
        for the settle time."""
        order = _paid_order()
        shipment = _pending_shipment(order)
        BoxNowShipment.objects.filter(pk=shipment.pk).update(
            parcel_id="9219709201", parcel_state=BoxNowParcelState.CANCELED
        )
        BoxNowCancellation.reset_shipment_for_reissue(shipment)
        http.answer(_CREATE, _response(400, _P410))
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "canceled")))
        with pytest.raises(BoxNowAPIError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        assert not BoxNowShipment.objects.get(pk=shipment.pk).metadata.get(
            "creation_uncertain_at"
        )
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "canceled")))

        BoxNowCancellation.cancel_shipment(shipment, reason="staff")

        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED

    def test_a_parcel_already_saved_clears_it(self, http):
        """Phase 3 finding its own parcel already on the row (saved by
        another path meanwhile) knows the outcome too."""
        order = _paid_order()
        shipment = _pending_shipment(
            order, creation_uncertain_at=timezone.now().isoformat()
        )
        BoxNowShipment.objects.filter(pk=shipment.pk).update(
            parcel_id="9219709201", parcel_state=BoxNowParcelState.NEW
        )

        BoxNowShipmentCreation._persist_parcel(
            order,
            shipment.pk,
            delivery_request_id=None,
            parcel_id="9219709201",
            record={},
        )

        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] is None

    def test_a_p410_keeps_it(self, http):
        """P410 proves an earlier request created something; a lookup that
        lists nothing yet must not end the uncertainty."""
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(
            _CREATE,
            requests.ReadTimeout("read timed out"),
            _response(400, _P410),
        )
        http.answer(_LOOKUP, _lookup(), _lookup())
        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        with pytest.raises(BoxNowAPIError):
            BoxNowShipmentCreation.create_shipment_for_order(order)

        with pytest.raises(BoxNowRetryableError):
            BoxNowCancellation.cancel_shipment(shipment, reason="customer")

        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] is not None
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION

    def test_a_saved_parcel_clears_it(self, http):
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(
            _CREATE,
            requests.ReadTimeout("read timed out"),
            _response(400, _P410),
        )
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))
        with pytest.raises(BoxNowRetryableError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        assert BoxNowShipment.objects.get(pk=shipment.pk).metadata[
            "creation_uncertain_at"
        ]

        BoxNowShipmentCreation.create_shipment_for_order(order)

        shipment.refresh_from_db()
        assert shipment.parcel_id == "9219709201"
        assert shipment.metadata["creation_uncertain_at"] is None
