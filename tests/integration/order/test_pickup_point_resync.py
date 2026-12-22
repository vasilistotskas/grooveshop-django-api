"""A pickup point the carrier's catalogue does not hold yet.

BOX NOW's widget can show a locker before the daily sync stores it. Order
creation then resyncs the carrier's catalogue once, within a deadline and
behind a guard, and orders the point if the resync finds it.
"""

from __future__ import annotations

import logging
import threading
from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

import pytest
from django.db.backends.base.base import BaseDatabaseWrapper
from django.test import override_settings
from django.urls import reverse
from redis.exceptions import ConnectionError as RedisConnectionError

from core.cache_backend import REDIS_UNAVAILABLE, STRICT_CACHE_UNAVAILABLE_CODE
from order.models.order import Order
from order.throttles import OrderCreateAnonThrottle, OrderCreateThrottle
from shipping.models import ShippingProvider, ShippingRate
from shipping_acs import config as acs_config
from shipping_acs.factories import AcsStationFactory
from shipping_boxnow.catalogue import remember_catalogues
from shipping_boxnow.exceptions import BoxNowAPIError
from shipping_boxnow.models import BoxNowLocker
from tests.utils.checkout import UNQUOTED, UNQUOTED_DIGEST
from tests.utils.checkout_quote import _checkout
from tests.utils.legal import shown_legal_documents
from tests.utils.locker_orders import (
    BUYER,
    default_compartment_size,
    locker_order_body,
    order_serializer,
    post_locker_order,
)
from tests.utils.redis import private_cache, stopped_default_cache
from tests.utils.shipping import enable_rate

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("checkout_legal_documents"),
]


def _destination(external_id: str, country: str) -> dict:
    """A destination as BOX NOW's ``/api/v1/destinations`` lists it."""
    return {
        "id": external_id,
        "locationType": "apm",
        "name": f"Locker {external_id}",
        "title": external_id,
        "lat": "37.9750",
        "lng": "23.7350",
        "addressLine1": "Ermou 40",
        "addressLine2": "Athens",
        "postalCode": "105 63",
        "country": country,
    }


@pytest.fixture
def resync(locker_checkout):
    """BOX NOW's client mocked at its boundary, and a cache of the test's
    own for the resync guard."""
    client = MagicMock()
    client.return_value.partner_id = "1"
    client.return_value.list_destinations.return_value = [
        _destination("4", locker_checkout.country.alpha_2)
    ]
    with (
        patch("shipping_boxnow.client.BoxNowClient", client),
        patch("django.core.cache.cache", private_cache()),
    ):
        yield client.return_value.list_destinations
        _join_resync_threads()


def _join_resync_threads() -> None:
    """Wait for every resync thread the test started, while its mocks
    and database are still there: one left running past its test makes
    its queries after the teardown and logs their refusal into the next
    test on the worker."""
    for thread in threading.enumerate():
        if thread.name == RESYNC_THREAD:
            thread.join(10)
            assert not thread.is_alive(), "a resync thread outlived its test"


REFUSED = "refused"


@contextmanager
def _counting_order_throttles():
    """Give the order-create throttles a real budget (the suite's rates
    are ``None``, which never reads the cache) and record what each
    decided: True, or ``REFUSED`` when Redis made it refuse."""
    allowed: list[object] = []

    def recording(decide):
        def allow_request(throttle, request, view):
            try:
                decision = decide(throttle, request, view)
            except REDIS_UNAVAILABLE:
                allowed.append(REFUSED)
                raise
            allowed.append(decision)
            return decision

        return allow_request

    with ExitStack() as stack:
        stack.enter_context(
            patch.dict(
                OrderCreateThrottle.THROTTLE_RATES,
                {
                    OrderCreateThrottle.scope: "1000/minute",
                    OrderCreateAnonThrottle.scope: "1000/minute",
                },
            )
        )
        for throttle in (OrderCreateThrottle, OrderCreateAnonThrottle):
            stack.enter_context(
                patch.object(
                    throttle,
                    "allow_request",
                    recording(throttle.allow_request),
                )
            )
        yield allowed


# The resync runs on a thread with a connection of its own
# (``pickup_points._resync_within_deadline``), which sees only committed
# rows: these tests run outside the test's transaction.
RESYNC = pytest.mark.django_db(transaction=True)
RESYNC_THREAD = "pickup-point-resync"


@RESYNC
class TestALockerTheCatalogueDoesNotHoldYet:
    """A locker BOX NOW's widget shows before the daily sync holds it."""

    def test_is_refused_when_the_resync_does_not_list_it(
        self, locker_checkout, resync, documented
    ):
        response = post_locker_order(locker_checkout, boxnow_locker_id="99")

        assert response.status_code == 400, response.content
        documented(response, "/api/v1/order", "post")
        assert response.json()["fields"]["boxnowLockerId"][0]["code"] == (
            "pickup_point_unknown"
        )
        resync.assert_called_once()
        assert not Order.objects.exists()

    def test_a_stale_legal_text_starts_no_resync(self, locker_checkout, resync):
        """Order creation judges the legal texts the buyer was shown
        first (#1140): a version that is not the one in force refuses the
        order before the body's validation could resync the catalogue."""
        stale = "0" * 64

        response = post_locker_order(
            locker_checkout,
            boxnow_locker_id="99",
            legal_documents=[
                {"slug": "terms", "content_hash": stale},
                {"slug": "privacy", "content_hash": stale},
            ],
        )

        assert response.status_code == 409, response.content
        assert response.json()["code"] == "legal_document_changed"
        resync.assert_not_called()
        assert not Order.objects.exists()

    def test_a_withdrawn_locker_is_looked_up_again(
        self, locker_checkout, resync
    ):
        """The sync keeps a withdrawn locker's row and marks it inactive;
        an order for it counts as a miss."""
        locker_checkout.locker.is_active = False
        locker_checkout.locker.save()
        resync.return_value = []

        refused = post_locker_order(locker_checkout)

        assert refused.status_code == 400, refused.content
        assert refused.json()["fields"]["boxnowLockerId"][0]["code"] == (
            "pickup_point_unknown"
        )
        resync.assert_called_once()

    def test_a_locker_the_carrier_lists_again_is_ordered(
        self, locker_checkout, resync
    ):
        locker_checkout.locker.is_active = False
        locker_checkout.locker.save()

        response = post_locker_order(locker_checkout)

        assert response.status_code == 201, response.content
        resync.assert_called_once()

    def test_a_resync_past_its_deadline_is_refused_and_logged(
        self, locker_checkout, resync, settings, caplog
    ):
        settings.PICKUP_POINT_RESYNC_TIMEOUT_SECONDS = 1
        # The resync runs until the test lets it go, so "the request did
        # not wait for it" is a fact to check, not a race against a clock
        # (a busy CI runner took longer than any fixed margin).
        let_go = threading.Event()
        finished = threading.Event()

        def stuck_resync(**_kw):
            let_go.wait(timeout=30)
            finished.set()
            return []

        resync.side_effect = stuck_resync
        # The deadline itself: the request waits on the resync thread for
        # the configured time, and only for that.
        joins: list[tuple[str, float | None]] = []
        real_join = threading.Thread.join

        def recorded_join(thread, timeout=None):
            joins.append((thread.name, timeout))
            return real_join(thread, timeout)

        try:
            with (
                caplog.at_level(
                    logging.WARNING, logger="shipping.pickup_points"
                ),
                patch.object(threading.Thread, "join", recorded_join),
            ):
                response = post_locker_order(
                    locker_checkout, boxnow_locker_id="77"
                )
            answered_while_running = not finished.is_set()
        finally:
            let_go.set()

        assert response.status_code == 400, response.content
        assert response.json()["fields"]["boxnowLockerId"][0]["code"] == (
            "pickup_point_unknown"
        )
        assert answered_while_running
        assert ("pickup-point-resync", 1) in joins
        assert "did not finish within 1 s" in caplog.text

    def test_a_malformed_id_never_starts_a_resync(
        self, locker_checkout, resync
    ):
        # No quote: the quote refuses the same id on its field.
        response = locker_checkout.client.post(
            reverse("order-list"),
            {
                **BUYER,
                "country_id": locker_checkout.country.alpha_2,
                "pay_way_id": locker_checkout.pay_way.id,
                "terms_accepted": True,
                "legal_documents": shown_legal_documents(),
                "shipping_kind": "pickup_point",
                "shipping_provider_code": "boxnow",
                "boxnow_locker_id": "9" * 65,
                "expected_total": UNQUOTED,
                "expected_cart_digest": UNQUOTED_DIGEST,
            },
            format="json",
            HTTP_X_CART_ID=str(locker_checkout.cart.uuid),
        )

        assert response.status_code == 400, response.content
        assert "boxnowLockerId" in response.json()["fields"]
        resync.assert_not_called()

    def test_a_body_refused_for_another_field_starts_no_resync(
        self, locker_checkout, resync
    ):
        with patch(
            "order.checkout.billing.features.feature_on", return_value=True
        ):
            response = post_locker_order(
                locker_checkout,
                boxnow_locker_id="77",
                document_type="INVOICE",
                billing_vat_id="094014201",
                billing_company_name="Acme ΑΕ",
                billing_tax_office="Α' Αθηνών",
                billing_activity="Εμπόριο",
            )

        assert response.status_code == 400, response.content
        assert "billingStreet" in response.json()["fields"]
        resync.assert_not_called()

    def test_a_store_without_lockers_in_that_country_starts_no_resync(
        self, locker_checkout, resync
    ):
        ShippingRate.objects.filter(
            zone__country=locker_checkout.country, kind="pickup_point"
        ).update(is_active=False)

        response = order_serializer(
            country=locker_checkout.country,
            shipping_kind="pickup_point",
            shipping_provider_code="boxnow",
            boxnow_locker_id="77",
        )

        assert not response.is_valid()
        assert response.errors["boxnow_locker_id"][0].code == (
            "pickup_point_unknown"
        )
        resync.assert_not_called()

    def test_is_found_by_a_resync_and_ordered_at_its_address_on_stage(
        self, locker_checkout, resync
    ):
        """A stage store checks no size: the resynced locker takes the
        order at the address BOX NOW lists."""
        resync.return_value.append(
            _destination("77", locker_checkout.country.alpha_2)
        )

        response = post_locker_order(locker_checkout, boxnow_locker_id="77")

        assert response.status_code == 201, response.content
        resync.assert_called_once()
        order = Order.objects.get()
        assert (order.street, order.street_number, order.city) == (
            "Ermou",
            "40",
            "Athens",
        )

    def test_is_found_by_a_resync_and_sized_from_the_last_catalogue(
        self, locker_checkout, resync
    ):
        """The resync brings the locker's address; its compartment sizes
        come from the store's last catalogue, so the order goes now."""

        country = locker_checkout.country.alpha_2
        remember_catalogues(
            {country: {"4": [[1, 2, 3], 1.0], "77": [[2], 1.0]}}
        )
        default_compartment_size(2)
        resync.return_value.append(_destination("77", country))

        # A store on BOX NOW's live network, on every thread: the resync
        # runs on one of its own under the store's schema
        # (``pickup_points._resync_within_deadline``), where a stand-in
        # tenant bound on the test's connection is not seen.
        with patch(
            "shipping_boxnow.catalogue.box_now_credentials",
            return_value={"live_mode": True},
        ):
            response = post_locker_order(locker_checkout, boxnow_locker_id="77")

        assert response.status_code == 201, response.content
        resync.assert_called_once()
        locker = BoxNowLocker.objects.get(external_id="77")
        assert locker.compartment_sizes == [2]

    @pytest.mark.usefixtures("boxnow_live_network")
    def test_is_found_by_a_resync_but_refused_until_its_sizes_are_known(
        self, locker_checkout, resync
    ):
        """No catalogue kept by the store (or one without the locker): it
        lists no size, so whether it takes the order cannot be told."""
        resync.return_value.append(
            _destination("77", locker_checkout.country.alpha_2)
        )

        response = post_locker_order(locker_checkout, boxnow_locker_id="77")

        assert response.status_code == 400, response.content
        assert response.json()["fields"]["boxnowLockerId"][0]["code"] == (
            "pickup_point_size_unknown"
        )
        resync.assert_called_once()
        assert (
            BoxNowLocker.objects.get(external_id="77").compartment_sizes == []
        )
        assert not Order.objects.exists()

    def test_is_refused_when_the_resync_does_not_hold_it_either(
        self, locker_checkout, resync
    ):
        response = post_locker_order(locker_checkout, boxnow_locker_id="77")

        assert response.status_code == 400, response.content
        assert response.json()["fields"]["boxnowLockerId"][0]["code"] == (
            "pickup_point_unknown"
        )
        resync.assert_called_once()
        assert not Order.objects.exists()

    def test_a_second_miss_inside_the_guard_syncs_nothing(
        self, locker_checkout, resync
    ):
        first = post_locker_order(locker_checkout, boxnow_locker_id="77")
        second = post_locker_order(locker_checkout, boxnow_locker_id="78")

        assert first.status_code == second.status_code == 400
        resync.assert_called_once()

    def test_a_request_during_a_sync_past_its_deadline_starts_no_other(
        self, locker_checkout, resync, settings
    ):
        """The guard is taken before the thread starts: a sync the first
        request stopped waiting for still holds it."""
        settings.PICKUP_POINT_RESYNC_TIMEOUT_SECONDS = 1
        release, finished = threading.Event(), threading.Event()

        def slow(**_kw):
            try:
                release.wait(10)
                return []
            finally:
                finished.set()

        resync.side_effect = slow
        try:
            first = post_locker_order(locker_checkout, boxnow_locker_id="77")
            second = post_locker_order(locker_checkout, boxnow_locker_id="78")
        finally:
            release.set()
            assert finished.wait(10)

        assert first.status_code == second.status_code == 400
        resync.assert_called_once()

    def test_a_sync_failing_after_its_deadline_is_logged_and_closed(
        self, locker_checkout, resync, settings, caplog
    ):
        """Nobody reads the result of a sync past its deadline: its thread
        logs the failure itself and closes the connection it opened."""
        settings.PICKUP_POINT_RESYNC_TIMEOUT_SECONDS = 1
        release, closed = threading.Event(), threading.Event()
        close = BaseDatabaseWrapper.close

        def late_failure(**_kw):
            release.wait(10)
            raise BoxNowAPIError(503, message="down")

        def recording_close(wrapper):
            if threading.current_thread().name == RESYNC_THREAD:
                closed.set()
            return close(wrapper)

        resync.side_effect = late_failure
        with (
            patch.object(BaseDatabaseWrapper, "close", recording_close),
            caplog.at_level(logging.ERROR, logger="shipping.pickup_points"),
        ):
            response = post_locker_order(locker_checkout, boxnow_locker_id="77")
            release.set()
            assert closed.wait(10)

        assert response.status_code == 400, response.content
        assert "Resync of the boxnow catalogue for pickup point" in (
            caplog.text
        )
        (logged,) = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert logged.threadName == RESYNC_THREAD
        assert isinstance(logged.exc_info[1], BoxNowAPIError)

    def test_a_carrier_that_fails_the_resync_is_refused_and_logged(
        self, locker_checkout, resync, caplog
    ):
        resync.side_effect = BoxNowAPIError(503, message="down")

        with caplog.at_level(logging.ERROR, logger="shipping.pickup_points"):
            response = post_locker_order(locker_checkout, boxnow_locker_id="77")

        assert response.status_code == 400, response.content
        assert response.json()["fields"]["boxnowLockerId"][0]["code"] == (
            "pickup_point_unknown"
        )
        assert "Resync of the boxnow catalogue" in caplog.text
        assert not Order.objects.exists()

    def test_redis_failing_mid_request_is_a_temporary_503_without_a_resync(
        self, locker_checkout, resync, caplog, settings, documented
    ):
        """Redis fails after the order throttles counted the request and
        before the guard's ``cache.add``: no resync runs and the point is
        not judged. The fault is ours, so the answer is a retryable 503
        with ``Retry-After`` and no field error, never
        ``pickup_point_unknown`` and never a 500."""
        settings.PICKUP_POINT_CHECK_RETRY_AFTER_SECONDS = 30
        with (
            _counting_order_throttles() as allowed,
            patch(
                "django.core.cache.cache.add",
                side_effect=RedisConnectionError("down"),
            ),
            caplog.at_level(logging.WARNING, logger="shipping.pickup_points"),
        ):
            response = post_locker_order(locker_checkout, boxnow_locker_id="77")

        assert allowed == [True, True]
        assert response.status_code == 503, response.content
        documented(response, "/api/v1/order", "post")
        assert response["Retry-After"] == "30"
        body = response.json()
        assert body["code"] == "pickup_point_check_unavailable"
        assert "fields" not in body
        resync.assert_not_called()
        (logged,) = [
            r
            for r in caplog.records
            if "the cache holding its guard is unavailable" in r.getMessage()
        ]
        assert logged.levelno == logging.WARNING
        assert not Order.objects.exists()

    def test_a_sustained_redis_outage_is_refused_by_the_order_throttles(
        self, locker_checkout, resync, settings
    ):
        """Redis down from the start of the request: the fail-closed order
        throttles refuse first (``core.middleware.strict_cache``'s 503
        ``temporarily_unavailable``, no ``Retry-After``), so the pickup
        point is never looked for."""
        order = locker_order_body(locker_checkout, boxnow_locker_id="77")
        stopped = stopped_default_cache(settings.CACHES["default"])
        with (
            _counting_order_throttles() as allowed,
            override_settings(CACHES={"default": stopped}),
        ):
            response = locker_checkout.client.post(
                reverse("order-list"),
                order,
                format="json",
                HTTP_X_CART_ID=str(locker_checkout.cart.uuid),
            )

        assert allowed == [REFUSED]
        assert response.status_code == 503, response.content
        assert response.json()["code"] == STRICT_CACHE_UNAVAILABLE_CODE
        assert "Retry-After" not in response
        resync.assert_not_called()
        assert not Order.objects.exists()

    def test_a_known_locker_asks_the_carrier_nothing(
        self, locker_checkout, resync
    ):
        response = post_locker_order(locker_checkout)

        assert response.status_code == 201, response.content
        resync.assert_not_called()


@RESYNC
class TestAStationTheCatalogueDoesNotHoldYet:
    def test_is_found_by_a_resync_of_its_country(self):
        ShippingProvider.objects.filter(code="acs").update(is_active=True)
        country = _checkout().country
        enable_rate(country, provider_code="acs", kind="pickup_point")
        # The store offers ACS lockers there: the catalogue holds others
        # of the kinds the country is synced for.
        AcsStationFactory(
            country_code=country.alpha_2,
            shop_kind=acs_config.shop_kinds_for_country(country.alpha_2)[0],
        )
        client = MagicMock()
        # ``Acs_Stations`` rows as ACS lists them, for every kind asked.
        client.return_value.stations.return_value = [
            {
                "ACS_SHOP_STATION_ID_EN": "ATH77",
                "ACS_SHOP_BRANCH_ID": "3",
                "ACS_SHOP_STATION_DESCR": "Smartpoint Ιπποκράτους",
                "ACS_SHOP_ADDRESS": "Ιπποκράτους 33",
                "ACS_SHOP_AREA_DESCR": "Αθήνα",
                "ACS_SHOP_ZIPCODE": "10680",
            }
        ]
        with (
            patch("shipping_acs.client.AcsClient", client),
            patch("shipping_acs.config.is_configured", return_value=True),
            patch("django.core.cache.cache", private_cache()),
        ):
            serializer = order_serializer(
                country=country,
                shipping_kind="pickup_point",
                shipping_provider_code="acs",
                acs_station_external_id="ATH77",
                acs_station_branch="3",
            )

            assert serializer.is_valid(), serializer.errors
        client.return_value.stations.assert_called()
        assert {
            call.kwargs["country"]
            for call in client.return_value.stations.call_args_list
        } == {country.alpha_2}
        data = serializer.validated_data
        assert (data["street"], data["street_number"], data["city"]) == (
            "Ιπποκράτους",
            "33",
            "Αθήνα",
        )
