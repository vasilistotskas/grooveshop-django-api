"""The sweep that settles creations of unknown outcome, its locks and BoxNow's rate limits."""

from __future__ import annotations

from datetime import timedelta
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from order.enum.status import OrderStatus, PaymentStatus
from shipping.services import ShippingService
from shipping_boxnow import tasks as boxnow_tasks
from shipping_boxnow.client import BoxNowClient
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.exceptions import (
    BoxNowRetryableError,
)
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.claims import BoxNowMintClaims, Release
from shipping_boxnow.services.creation import BoxNowShipmentCreation
from shipping_boxnow.services.tracking import BoxNowTracking
from shipping_boxnow.services.uncertain import BoxNowUncertainCreation
from shipping_boxnow.tasks import (
    create_boxnow_shipment_for_order,
    poll_boxnow_tracking_batch,
    poll_boxnow_tracking_one,
    settle_uncertain_boxnow_creations,
)
from tests.unit.shipping_boxnow.orphan_parcel.support import (
    _CREATE,
    _LOOKUP,
    _LOOKUPS,
    _P410,
    _age_the_stamp,
    _cancel,
    _canceled_order,
    _locked_tables,
    _lookup,
    _notes,
    _paid_order,
    _parcel,
    _pending_shipment,
    _rate_limited,
    _refunded_in_full_order,
    _settled,
    _token_answers,
)
from tests.unit.shipping_boxnow.test_client_error_mapping import (
    _response,
)
from tests.unit.shipping_boxnow.test_service import _build_envelope

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("boxnow_configured_tenant"),
]


class TestTheSweepSettlesUncertainCreations:
    """#712: once the settle time has passed, the sweep asks BoxNow once
    more and settles the shipment, since the creation task's retries ran
    out long before."""

    def test_a_canceled_orders_parcel_is_canceled_at_boxnow(self, http):
        shipment = _settled(_canceled_order())
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))
        http.answer(_cancel("9219709201"), _response(200, {}))

        outcome = BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        assert outcome == "canceled"
        assert http.routes() == [*_LOOKUPS, _cancel("9219709201")]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id == "9219709201"

    def test_an_order_refunded_in_full_has_its_parcel_canceled(self, http):
        """Refunded in full while the creation's outcome was unknown: the
        order stays PROCESSING, and the parcel BoxNow holds must not leave
        (CodeRabbit on #798)."""
        order = _refunded_in_full_order()
        shipment = _settled(order)
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))
        http.answer(_cancel("9219709201"), _response(200, {}))

        outcome = BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        assert outcome == "canceled"
        assert http.routes() == [*_LOOKUPS, _cancel("9219709201")]
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.metadata["creation_uncertain_at"] is None
        order.refresh_from_db()
        assert not order.tracking_number
        assert any("refunded in full" in note for note in _notes(order))

    def test_a_refund_reversed_before_the_cancel_leaves_it_to_the_next_run(
        self, http
    ):
        """The sweep decided on a refund in full; the refund came back
        before the cancel: nothing is cancelled, the order ships."""
        order = _refunded_in_full_order()
        shipment = _settled(order)
        real = BoxNowUncertainCreation._settle_for_an_order_that_ships_nothing.__func__

        def reversed_first(cls, shipment):
            type(order).objects.filter(pk=order.pk).update(
                payment_status=PaymentStatus.COMPLETED
            )
            return real(cls, shipment)

        with patch.object(
            BoxNowUncertainCreation,
            "_settle_for_an_order_that_ships_nothing",
            classmethod(reversed_first),
        ):
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "not_due"
        assert http.routes() == []
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        assert shipment.metadata["creation_uncertain_at"]

    def test_a_parcel_taken_over_by_the_settle_gets_its_receipt(
        self, http, django_capture_on_commit_callbacks
    ):
        """A parcel the settle takes over is a live shipment like a created
        one: the order's first tracking number issues its receipt (#747)."""
        shipment = _settled(_paid_order())
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))

        with (
            patch("order.signals.handlers.receipt_issuable", return_value=True),
            patch("order.signals.handlers.issue_receipt_for_pickup") as issue,
            django_capture_on_commit_callbacks(execute=True),
        ):
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "taken_over"
        issue.assert_called_once_with(shipment.order_id)

    def test_a_canceled_order_with_nothing_listed_cancels_locally(self, http):
        shipment = _settled(_canceled_order())
        http.answer(_LOOKUP, _lookup())

        outcome = BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        assert outcome == "canceled"
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED
        assert shipment.parcel_id is None

    def test_a_cancel_boxnow_refuses_is_noted_once(self, http):
        order = _canceled_order()
        shipment = _settled(order)
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "in-transit")))

        outcome = BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)
        again = BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        assert outcome == "cancel_refused"
        assert again == "not_due"
        assert http.routes() == _LOOKUPS
        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] is None
        # The parcel BoxNow lists is still live: the lock stays with staff.
        assert shipment.metadata["staff_check_at"]
        assert ShippingService.has_live_voucher(shipment.order)
        assert any("did not cancel" in note for note in _notes(order))

    def test_a_live_orders_parcel_is_saved(self, http):
        order = _paid_order()
        shipment = _settled(order)
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "new")))

        outcome = BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        assert outcome == "taken_over"
        shipment.refresh_from_db()
        assert shipment.parcel_id == "9219709201"
        assert shipment.parcel_state == BoxNowParcelState.NEW
        assert shipment.metadata["creation_uncertain_at"] is None
        assert shipment.metadata["mint_started_at"] is None
        # A parcel saved is known: nothing is left to check.
        assert not shipment.metadata.get("staff_check_at")
        order.refresh_from_db()
        assert order.tracking_number == "9219709201"

    @pytest.mark.assert_english
    def test_a_live_order_with_nothing_listed_is_settled_and_staff_told(
        self, http
    ):
        shipment = _settled(_paid_order())
        http.answer(_LOOKUP, _lookup())

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "not_created"
        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] is None
        assert shipment.metadata["mint_started_at"] is None
        assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION
        alert.assert_called_once()
        assert "Create BoxNow parcel now" in alert.call_args.kwargs["remedy"]
        # BoxNow lists nothing, so no parcel is held: the lock goes.
        assert not shipment.metadata.get("staff_check_at")
        assert not ShippingService.has_live_voucher(shipment.order)

    def test_staff_already_told_of_a_refusal_are_not_told_again(self, http):
        shipment = _settled(
            _paid_order(),
            last_error={
                "type": "BoxNowAPIError",
                "code": "P401",
                "message": "Invalid locker",
                "status_code": 400,
                "response_text": "",
                "staff_alerted": True,
            },
        )
        http.answer(_LOOKUP, _lookup())

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "not_created"
        alert.assert_not_called()

    def test_a_parcel_for_other_terms_is_left_to_staff(self, http):
        shipment = _settled(_paid_order())
        http.answer(
            _LOOKUP,
            _lookup(
                _parcel(
                    "9219709201",
                    "new",
                    delivery_request={"destination": {"locationId": "other"}},
                )
            ),
        )

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "not_taken_over"
        shipment.refresh_from_db()
        assert shipment.parcel_id is None
        assert shipment.metadata["creation_uncertain_at"] is None
        alert.assert_called_once()
        # BoxNow lists a parcel nothing here records: the order's delivery
        # stays locked until staff have checked.
        assert shipment.metadata["staff_check_at"]
        assert ShippingService.has_live_voucher(shipment.order)

    def test_staff_releasing_the_check_unlocks_the_delivery(self, http):
        shipment = _settled(_paid_order())
        http.answer(
            _LOOKUP,
            _lookup(
                _parcel(
                    "9219709201",
                    "new",
                    delivery_request={"destination": {"locationId": "other"}},
                )
            ),
        )
        BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        released = BoxNowMintClaims.release_delivery_lock(shipment.pk)
        again = BoxNowMintClaims.release_delivery_lock(shipment.pk)

        assert (released, again) == (Release(True, 0, 0), Release(False, 0, 0))
        assert not ShippingService.has_live_voucher(shipment.order)

    def test_a_lookup_that_fails_leaves_it_for_the_next_run(self, http):
        shipment = _settled(_paid_order())
        stamp = shipment.metadata["creation_uncertain_at"]
        http.answer(_LOOKUP, _response(503, text="busy"))

        with pytest.raises(BoxNowRetryableError):
            BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] == stamp
        assert shipment.metadata["mint_started_at"] is None

    @pytest.mark.parametrize(
        "fresh_key",
        [
            pytest.param("creation_uncertain_at", id="still-settling"),
            pytest.param("mint_started_at", id="creation-in-flight"),
        ],
    )
    def test_nothing_is_asked_before_it_is_due(self, http, fresh_key):
        # Stamped when the test runs, never at collection: a run that
        # starts minutes after collection would find them stale.
        shipment = _settled(
            _paid_order(), **{fresh_key: timezone.now().isoformat()}
        )

        outcome = BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        assert outcome == "not_due"
        assert http.calls == []

    def test_the_task_settles_every_due_shipment(self, http):
        due = _settled(_canceled_order())
        _pending_shipment(
            _paid_order(), creation_uncertain_at=timezone.now().isoformat()
        )
        http.answer(_LOOKUP, _lookup())

        result = settle_uncertain_boxnow_creations.run()

        assert result == {"canceled": 1, "not_due": 1}
        due.refresh_from_db()
        assert due.parcel_state == BoxNowParcelState.CANCELED


class TestTheThirdReview:
    """What the sweep and the creation task decide at the edges."""

    def test_staff_alerted_of_a_non_4xx_refusal_are_not_told_again(self, http):
        """The creation task alerts on every BoxNowAPIError it does
        not retry, an unreadable lookup (status 200) included, so the
        sweep reads what was alerted, never a status range."""
        order = _paid_order()
        shipment = _pending_shipment(order)
        http.answer(_CREATE, _response(400, _P410))
        http.answer(_LOOKUP, _response(200, text="<html>maintenance</html>"))
        with patch("shipping.alerts.alert_admins_shipment_creation_failed"):
            result = create_boxnow_shipment_for_order.run(order.id)
        assert result["status"] == "boxnow_api_error"
        _age_the_stamp(shipment)
        http.answer(_LOOKUP, _lookup())

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "not_created"
        alert.assert_not_called()

    def test_a_refused_cancel_in_the_task_ends_the_uncertainty(self, http):
        """Reported once, by the task; the sweep has nothing left."""
        order = _canceled_order()
        shipment = _settled(order)
        http.answer(_LOOKUP, _lookup(_parcel("9219709201", "in-transit")))

        result = create_boxnow_shipment_for_order.run(order.id)
        outcome = BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        assert result["status"] == "boxnow_cancel_refused"
        assert outcome == "not_due"
        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] is None
        assert shipment.metadata["staff_check_at"]
        assert sum("did not cancel" in note for note in _notes(order)) == 1

    def test_an_order_canceled_during_the_lookup_is_canceled(self, http):
        """The sweep re-reads the order before acting on what it
        found; a canceled one gets its cancel, not a "Create" alert."""
        order = _paid_order()
        shipment = _settled(order)

        def cancel_the_order_while_boxnow_answers():
            type(order).objects.filter(pk=order.pk).update(
                status=OrderStatus.CANCELED
            )
            return _lookup()

        http.answer(_LOOKUP, cancel_the_order_while_boxnow_answers)
        http.answer(_LOOKUP, _lookup())

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "canceled"
        alert.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.parcel_state == BoxNowParcelState.CANCELED

    def test_the_fanout_includes_suspended_stores(self):
        """A canceled order's parcel may be live at BoxNow whether
        or not its store is suspended."""
        with patch("shipping_boxnow.tasks.run_for_all_tenants") as run:
            boxnow_tasks.fanout_settle_uncertain_boxnow_creations()

        run.assert_called_once_with(
            "shipping_boxnow.tasks.settle_uncertain_boxnow_creations",
            include_suspended=True,
        )

    def test_a_lookup_boxnow_refuses_is_handed_to_staff(self, http):
        """A deterministic refusal of the lookup would answer the same on
        every run: staff are told at once and the uncertainty ends."""
        shipment = _settled(_paid_order())
        http.answer(_LOOKUP, _response(400, {"code": "P400", "message": "bad"}))

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "lookup_refused"
        alert.assert_called_once()
        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] is None
        assert shipment.metadata["mint_started_at"] is None
        # Nothing says whether BoxNow holds a parcel: staff check first.
        assert shipment.metadata["staff_check_at"]
        assert ShippingService.has_live_voucher(shipment.order)

    def test_the_task_counts_a_shipment_boxnow_did_not_answer_for(self, http):
        """No answer is left for the next run, and the rest go on."""
        shipment = _settled(_paid_order())
        http.answer(_LOOKUP, _response(503, text="busy"))

        result = settle_uncertain_boxnow_creations.run()

        assert result == {"unanswered": 1}
        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"]


class TestNoAnswerKeepsTheUncertainty:
    """A BoxNow outage (a token 5xx, a 429) is no answer and revoked
    credentials say nothing about a parcel: the uncertainty stays, so the
    sweep settles it once BoxNow answers again."""

    @pytest.mark.parametrize(
        "token",
        [
            pytest.param(_response(503, text="busy"), id="token-5xx"),
            pytest.param(_response(429, text="slow down"), id="token-429"),
        ],
    )
    def test_a_token_outage_is_left_for_the_next_run(self, http, token):
        shipment = _settled(_paid_order())
        stamp = shipment.metadata["creation_uncertain_at"]
        _token_answers(http, token)

        with (
            patch(
                "shipping.alerts.alert_admins_shipment_creation_failed"
            ) as alert,
            pytest.raises(BoxNowRetryableError),
        ):
            BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        alert.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] == stamp
        assert shipment.metadata["mint_started_at"] is None

    def test_a_rate_limited_lookup_is_left_for_the_next_run(self, http):
        shipment = _settled(_paid_order())
        stamp = shipment.metadata["creation_uncertain_at"]
        http.answer(_LOOKUP, _response(429, {"message": "Too many"}))

        with pytest.raises(BoxNowRetryableError):
            BoxNowUncertainCreation.settle_uncertain_creation(shipment.pk)

        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"] == stamp

    @pytest.mark.assert_english
    def test_revoked_credentials_keep_every_stamp_and_alert_once(self, http):
        first = _settled(_paid_order())
        second = _settled(_canceled_order())
        _token_answers(http, _response(401, {"error": "invalid_client"}))

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            settle_uncertain_boxnow_creations.run()
            settle_uncertain_boxnow_creations.run()

        alert.assert_called_once()
        assert "credentials" in alert.call_args.kwargs["remedy"]
        for shipment in (first, second):
            shipment.refresh_from_db()
            assert shipment.metadata["creation_uncertain_at"]
            assert shipment.metadata["mint_started_at"] is None
            assert shipment.parcel_state == BoxNowParcelState.PENDING_CREATION

    def test_revoked_credentials_on_a_canceled_order_keep_the_stamp(self, http):
        order = _canceled_order()
        shipment = _settled(order)
        _token_answers(http, _response(403, {"error": "forbidden"}))

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            result = create_boxnow_shipment_for_order.run(order.id)

        assert result["status"] == "boxnow_cancel_refused"
        alert.assert_not_called()
        shipment.refresh_from_db()
        assert shipment.metadata["creation_uncertain_at"]


class TestANewAttemptIsAlertedAgain:
    def test_a_new_claim_drops_the_old_alert_record(self, http):
        """Staff were alerted about a refusal; a later attempt whose
        answer is cut off must not inherit that record, or neither the task
        nor the sweep tells anyone about it."""
        order = _paid_order()
        shipment = _pending_shipment(
            order,
            mint_started_at=None,
            last_error={
                "type": "BoxNowAPIError",
                "code": "P401",
                "message": "Invalid locker",
                "status_code": 400,
                "response_text": "",
                "staff_alerted": True,
            },
        )
        http.answer(_CREATE, requests.exceptions.ChunkedEncodingError("cut"))
        with pytest.raises(requests.exceptions.ChunkedEncodingError):
            BoxNowShipmentCreation.create_shipment_for_order(order)
        assert (
            "staff_alerted"
            not in (
                BoxNowShipment.objects.get(pk=shipment.pk).metadata[
                    "last_error"
                ]
            )
        )
        _age_the_stamp(shipment)
        http.answer(_LOOKUP, _lookup())

        with patch(
            "shipping.alerts.alert_admins_shipment_creation_failed"
        ) as alert:
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "not_created"
        alert.assert_called_once()


class TestTheSweepLocksTheOrderFirst:
    """An order cancel locks the order, then the shipment
    (``OrderCancellation._cancel_order_locked`` → ``cancel_shipment``). The
    sweep takes them in that order too, and decides on a live order's
    empty lookup and clears its stamp in one locked step, so a cancel
    cannot slip in between."""

    def test_order_then_shipment_and_one_step_to_settle(self, http):
        shipment = _settled(_paid_order())
        http.answer(_LOOKUP, _lookup())

        with (
            patch("shipping.alerts.alert_admins_shipment_creation_failed"),
            CaptureQueriesContext(connection) as captured,
        ):
            outcome = BoxNowUncertainCreation.settle_uncertain_creation(
                shipment.pk
            )

        assert outcome == "not_created"
        assert _locked_tables(captured.captured_queries) == [
            "order_order",
            "shipping_boxnow_boxnowshipment",
            "order_order",
            "shipping_boxnow_boxnowshipment",
        ]


class TestEveryPathLocksTheOrderFirst:
    """Order, then shipment, on every BoxNow path that locks both, as an
    order cancel takes them. Reverting any path to the joined
    ``select_for_update().select_related("order")`` fails here."""

    @staticmethod
    def _locks(run) -> list[str]:
        with CaptureQueriesContext(connection) as captured:
            run()
        return _locked_tables(captured.captured_queries)

    def test_the_creation_phase_1_and_phase_3(self, http):
        order = _paid_order()
        _pending_shipment(order)
        http.answer(
            _CREATE,
            _response(200, {"id": "42224", "parcels": [{"id": "9219709201"}]}),
        )

        locks = self._locks(
            lambda: BoxNowShipmentCreation.create_shipment_for_order(order)
        )

        assert locks[:4] == [
            "order_order",
            "shipping_boxnow_boxnowshipment",
            "order_order",
            "shipping_boxnow_boxnowshipment",
        ]

    def test_the_webhook(self):
        shipment = BoxNowShipmentFactory(
            order=_paid_order(),
            parcel_id="9219709201",
            parcel_state=BoxNowParcelState.NEW,
        )
        envelope = _build_envelope(
            parcel_id=shipment.parcel_id, event="in-depot"
        )

        locks = self._locks(
            lambda: BoxNowTracking.apply_webhook_event(envelope)
        )

        assert locks[:2] == ["order_order", "shipping_boxnow_boxnowshipment"]

    def test_the_tracking_poll(self):
        shipment = BoxNowShipmentFactory(
            order=_paid_order(),
            parcel_id="9219709201",
            parcel_state=BoxNowParcelState.NEW,
        )
        client = MagicMock()
        client.return_value.get_parcel_info.return_value = {
            "data": [
                {
                    "id": shipment.parcel_id,
                    "state": "in-depot",
                    "events": [
                        {
                            "type": "in-depot",
                            "createTime": "2026-05-12T20:00:00Z",
                        }
                    ],
                }
            ],
            "pagination": {},
        }

        with patch("shipping_boxnow.client.BoxNowClient", client):
            locks = self._locks(
                lambda: BoxNowTracking.sync_shipment_state(shipment)
            )

        assert locks[:2] == ["order_order", "shipping_boxnow_boxnowshipment"]


class TestBoxNowRateLimits:
    """A 429 is retried no sooner than BoxNow's ``Retry-After`` says, and
    the store's other BoxNow work waits for it too instead of multiplying
    the calls BoxNow refused."""

    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            pytest.param("30", 30, id="seconds"),
            pytest.param(None, None, id="no-header"),
            pytest.param("999999", None, id="above-the-cap"),
        ],
    )
    def test_the_wait_travels_on_the_error(
        self, http, settings, header, expected
    ):
        client = BoxNowClient(session=http)
        http.answer(_LOOKUP, _rate_limited(header))

        with pytest.raises(BoxNowRetryableError) as raised:
            client.get_parcel_info(parcel_id="9219709201")

        wait = {
            "no-header": settings.BOXNOW_RATE_LIMIT_DEFAULT_SECONDS,
            "above-the-cap": settings.BOXNOW_RETRY_AFTER_MAX_SECONDS,
        }
        assert raised.value.retry_after == (
            expected
            if expected is not None
            else wait["no-header" if header is None else "above-the-cap"]
        )
        assert BoxNowClient.rate_limited_for() > 0

    @pytest.mark.parametrize(
        "header",
        [
            pytest.param("21600", id="hours"),
            pytest.param("99999999999999999999", id="beyond-a-countdown"),
        ],
    )
    def test_an_outages_wait_is_capped_too(self, http, settings, header):
        client = BoxNowClient(session=http)
        http.answer(_LOOKUP, _rate_limited(header, status=503))

        with pytest.raises(BoxNowRetryableError) as raised:
            client.get_parcel_info(parcel_id="9219709201")

        assert raised.value.retry_after == (
            settings.BOXNOW_RETRY_AFTER_MAX_SECONDS
        )

    def test_an_http_date_is_read_as_seconds_from_now(self, http):
        client = BoxNowClient(session=http)
        http.answer(
            _LOOKUP,
            _rate_limited(
                format_datetime(timezone.now() + timedelta(seconds=120))
            ),
        )

        with pytest.raises(BoxNowRetryableError) as raised:
            client.get_parcel_info(parcel_id="9219709201")

        assert 100 < raised.value.retry_after <= 120

    def test_a_non_ascii_digit_retry_after_falls_back_to_the_default_wait(
        self, http, settings
    ):
        client = BoxNowClient(session=http)
        http.answer(_LOOKUP, _rate_limited("²"))

        with pytest.raises(BoxNowRetryableError) as raised:
            client.get_parcel_info(parcel_id="9219709201")

        assert raised.value.retry_after == (
            settings.BOXNOW_RATE_LIMIT_DEFAULT_SECONDS
        )

    def test_a_task_retries_no_sooner_than_boxnow_asked(self):
        exc = BoxNowRetryableError(429, retry_after=120)

        with patch("celery.app.task.Task.retry") as retry:
            create_boxnow_shipment_for_order.retry(exc=exc, countdown=4)

        assert retry.call_args.kwargs["countdown"] == 120

    def test_the_poll_of_one_parcel_waits_while_rate_limited(self, http):
        shipment = BoxNowShipmentFactory(
            order=_paid_order(),
            parcel_id="9219709201",
            parcel_state=BoxNowParcelState.NEW,
        )
        BoxNowClient._note_rate_limit(60)

        result = poll_boxnow_tracking_one.run(shipment.pk)

        assert result["status"] == "rate_limited"
        assert http.calls == []

    def test_the_poll_batch_dispatches_nothing_while_rate_limited(self):
        BoxNowShipmentFactory(
            order=_paid_order(),
            parcel_id="9219709201",
            parcel_state=BoxNowParcelState.NEW,
        )
        BoxNowClient._note_rate_limit(60)

        with patch.object(poll_boxnow_tracking_one, "apply_async") as sent:
            result = poll_boxnow_tracking_batch.run()

        assert result["dispatched"] == 0
        sent.assert_not_called()

    def test_the_sweep_stops_its_run_at_the_first_rate_limit(self, http):
        _settled(_paid_order())
        _settled(_paid_order())
        http.answer(_LOOKUP, _rate_limited("30"))

        result = settle_uncertain_boxnow_creations.run()

        assert result == {"rate_limited": 1}
        assert http.routes() == [_LOOKUP]
