"""ViewContent and AddToCart sent from the server (django #1076).

The storefront's server reports them with the visitor's consent and the
browser's event id; only that server, a consenting visitor and a store that
can send queue anything, and the price is the database's.
"""

from __future__ import annotations

from decimal import Decimal
from unittest import mock

import pytest
from django.urls import reverse
from extra_settings.models import Setting
from kombu.exceptions import OperationalError
from rest_framework import status
from rest_framework.test import APIClient

from meta_capi import browse
from meta_capi.models import MetaCapiEventLog
from meta_capi.tasks import dispatch_browse_event
from meta_capi.throttles import ViewContentThrottle
from product.factories.product import ProductFactory
from product.models.product import Product
from tenant import celery as tenant_celery
from tenant.models import DeferredDispatch, TenantDomain
from tests.utils.staff import bind_store_tenant, unbind_store_tenant

pytestmark = pytest.mark.django_db

SECRET = "storefront-secret"
# The pixel's ids are UUIDs without hyphens.
EVENT_ID = "550e8400e29b41d4a716446655440000"
ORIGIN_SECRET = "edge-secret"


def storefront_headers(**overrides):
    headers = {
        "HTTP_X_INTERNAL_TOKEN": SECRET,
        "HTTP_X_CONSENT_ADS": "granted",
        "HTTP_X_META_EVENT_ID": EVENT_ID,
        "HTTP_X_META_FBP": "fb.1.1700000000.123456",
        "HTTP_X_META_FBC": "fb.1.1700000000.AbCdEf",
        "HTTP_USER_AGENT": "TestBrowser/1.0",
        "HTTP_X_ORIGIN_VERIFY": ORIGIN_SECRET,
        "HTTP_X_REAL_IP": "203.0.113.7",
    }
    headers.update(overrides)
    return {name: value for name, value in headers.items() if value is not None}


@pytest.fixture(autouse=True)
def secrets(settings):
    settings.NUXT_CACHE_PURGE_TOKEN = SECRET
    settings.ORIGIN_VERIFY_SECRET = ORIGIN_SECRET


@pytest.fixture
def store(capi_store):
    TenantDomain.objects.create(
        tenant=capi_store, domain="shop.example", is_primary=True
    )
    previous = bind_store_tenant(capi_store)
    yield capi_store
    unbind_store_tenant(previous)


@pytest.fixture
def product():
    """Its page shows 7.50 (an offer), not the 10.00 + VAT it lists."""
    product = ProductFactory(active=True, num_images=0, num_reviews=0, stock=20)
    Product.objects.filter(pk=product.pk).update(
        effective_price=Decimal("7.50")
    )
    return product


@pytest.fixture
def publish():
    with mock.patch.object(tenant_celery, "publish_or_drop") as publish:
        yield publish


def view(client, product_id, headers):
    return client.post(
        reverse("meta-capi-view-content"),
        {"productId": product_id},
        format="json",
        **headers,
    )


def add_to_cart(client, product, quantity, headers):
    return client.post(
        reverse("cart-item-list"),
        {"product": product.pk, "quantity": quantity},
        format="json",
        **headers,
    )


def sent_events(meta_send):
    return [call.args[0][0] for call in meta_send.call_args_list]


class TestViewContent:
    def test_it_is_sent_priced_from_the_database(
        self, store, product, meta_send, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = view(APIClient(), product.pk, storefront_headers())

        assert response.status_code == status.HTTP_202_ACCEPTED
        [event] = sent_events(meta_send)
        payload = event.normalize()
        assert payload["event_name"] == "ViewContent"
        assert payload["event_id"] == EVENT_ID
        assert payload["event_source_url"] == (
            f"https://shop.example{product.storefront_path}"
        )
        assert payload["user_data"] == {
            "client_ip_address": "203.0.113.7",
            "client_user_agent": "TestBrowser/1.0",
            "fbp": "fb.1.1700000000.123456",
            "fbc": "fb.1.1700000000.AbCdEf",
        }
        assert payload["custom_data"] == {
            "currency": "eur",
            "value": 7.5,
            "content_type": "product",
            "content_ids": [str(product.pk)],
            "content_name": product.safe_translation_getter(
                "name", language_code="el", any_language=True
            ),
            "contents": [
                {"id": str(product.pk), "quantity": 1, "item_price": 7.5}
            ],
        }

    def test_it_is_dated_when_the_visitor_did_it(
        self, store, product, meta_send, django_capture_on_commit_callbacks
    ):
        with (
            mock.patch.object(browse, "time") as clock,
            django_capture_on_commit_callbacks(execute=True),
        ):
            clock.time.return_value = 1_700_000_000.9
            view(APIClient(), product.pk, storefront_headers())

        [event] = sent_events(meta_send)
        assert event.event_time == 1_700_000_000

    def test_the_final_price_is_used_without_an_effective_one(
        self, store, product, meta_send, django_capture_on_commit_callbacks
    ):
        Product.objects.filter(pk=product.pk).update(effective_price=None)
        product.refresh_from_db()

        with django_capture_on_commit_callbacks(execute=True):
            view(APIClient(), product.pk, storefront_headers())

        [event] = sent_events(meta_send)
        assert event.custom_data.value == float(product.final_price.amount)

    def test_the_log_keeps_no_visitor_data_and_no_account(
        self, store, product, meta_send, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            view(APIClient(), product.pk, storefront_headers())

        row = MetaCapiEventLog.objects.get()
        assert (row.event_name, row.status) == ("ViewContent", "sent")
        assert (row.user_id, row.order_id) == (None, None)
        assert row.payload["user_data"] == {}

    def test_a_repeated_event_id_is_sent_once(
        self, store, product, meta_send, django_capture_on_commit_callbacks
    ):
        for _ in range(2):
            with django_capture_on_commit_callbacks(execute=True):
                view(APIClient(), product.pk, storefront_headers())

        assert meta_send.call_count == 1
        assert MetaCapiEventLog.objects.count() == 1

    @pytest.mark.parametrize(
        "token", [None, "", "wrong"], ids=["missing", "empty", "wrong"]
    )
    def test_only_the_storefront_server_may_call(
        self,
        store,
        product,
        publish,
        token,
        django_capture_on_commit_callbacks,
    ):
        # Everything else a storefront request carries, the edge's proof
        # included: any visitor's own request has that too.
        with django_capture_on_commit_callbacks(execute=True):
            response = view(
                APIClient(),
                product.pk,
                storefront_headers(HTTP_X_INTERNAL_TOKEN=token),
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        publish.assert_not_called()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"HTTP_X_CONSENT_ADS": None},
            {"HTTP_X_CONSENT_ADS": "denied"},
            {"HTTP_X_CONSENT_ADS": "true"},
            {"HTTP_X_META_EVENT_ID": None},
            {"HTTP_X_META_EVENT_ID": "purchase-12"},
        ],
        ids=["no-consent", "denied", "true", "no-event-id", "not-a-uuid"],
    )
    def test_without_consent_and_an_event_id_nothing_is_queued(
        self,
        store,
        product,
        publish,
        overrides,
        django_capture_on_commit_callbacks,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = view(
                APIClient(), product.pk, storefront_headers(**overrides)
            )

        assert response.status_code == status.HTTP_202_ACCEPTED
        publish.assert_not_called()

    @pytest.mark.parametrize(
        "field", ["meta_pixel_id", "meta_capi_access_token", None]
    )
    def test_a_store_that_cannot_send_queues_nothing(
        self,
        store,
        product,
        publish,
        field,
        django_capture_on_commit_callbacks,
    ):
        if field:
            setattr(store, field, "")
            store.save()
        else:
            Setting.objects.filter(name="META_CAPI_ENABLED").update(
                value_bool=False
            )

        with django_capture_on_commit_callbacks(execute=True):
            response = view(APIClient(), product.pk, storefront_headers())

        assert response.status_code == status.HTTP_202_ACCEPTED
        publish.assert_not_called()

    def test_a_product_shoppers_cannot_see_is_refused(
        self, store, product, publish, django_capture_on_commit_callbacks
    ):
        Product.objects.filter(pk=product.pk).update(active=False)

        with django_capture_on_commit_callbacks(execute=True):
            response = view(APIClient(), product.pk, storefront_headers())

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        [error] = response.json()["fields"]["productId"]
        assert error["code"] == "does_not_exist"
        publish.assert_not_called()

    def test_a_store_without_a_catalogue_has_no_route(
        self, store, product, publish
    ):
        Setting.objects.update_or_create(
            name="CATALOGUE_ENABLED",
            defaults={"value": False, "value_type": "bool"},
        )

        response = view(APIClient(), product.pk, storefront_headers())

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_the_budget_is_per_visitor(
        self, store, product, publish, monkeypatch
    ):
        monkeypatch.setattr(
            ViewContentThrottle,
            "THROTTLE_RATES",
            {"meta_view_content": "1/minute"},
        )
        client = APIClient()

        first = view(client, product.pk, storefront_headers())
        again = view(client, product.pk, storefront_headers())
        other = view(
            client,
            product.pk,
            storefront_headers(HTTP_X_REAL_IP="198.51.100.4"),
        )

        assert [first.status_code, again.status_code, other.status_code] == [
            status.HTTP_202_ACCEPTED,
            status.HTTP_429_TOO_MANY_REQUESTS,
            status.HTTP_202_ACCEPTED,
        ]

    def test_a_broker_outage_drops_the_event_and_stores_nothing(
        self,
        store,
        product,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        monkeypatch.setattr(tenant_celery, "_broker_down_until", 0.0)

        # apply_async is what every way of publishing calls.
        with (
            mock.patch.object(
                dispatch_browse_event,
                "apply_async",
                side_effect=OperationalError("broker unreachable"),
            ) as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = view(APIClient(), product.pk, storefront_headers())

        assert response.status_code == status.HTTP_202_ACCEPTED
        publish.assert_called_once()
        assert not DeferredDispatch.objects.exists()


class TestAddToCart:
    def test_it_reports_the_units_added_not_the_line_total(
        self, store, product, meta_send, django_capture_on_commit_callbacks
    ):
        client = APIClient()
        with django_capture_on_commit_callbacks(execute=True):
            first = add_to_cart(client, product, 1, storefront_headers())
        cart_id = first.json()["cart"]["uuid"]
        with django_capture_on_commit_callbacks(execute=True):
            add_to_cart(
                client,
                product,
                2,
                storefront_headers(
                    HTTP_X_CART_ID=cart_id,
                    HTTP_X_META_EVENT_ID="0" * 32,
                ),
            )

        assert first.status_code == status.HTTP_201_CREATED
        _, event = sent_events(meta_send)
        payload = event.normalize()
        assert payload["event_name"] == "AddToCart"
        assert payload["event_id"] == "0" * 32
        assert payload["custom_data"]["value"] == 15.0
        assert payload["custom_data"]["contents"] == [
            {"id": str(product.pk), "quantity": 2, "item_price": 7.5}
        ]

    @pytest.mark.parametrize(
        "quantity, expected", [(3, [2]), (1, [])], ids=["more", "same"]
    )
    def test_a_quantity_change_reports_only_an_increase(
        self,
        store,
        product,
        meta_send,
        quantity,
        expected,
        django_capture_on_commit_callbacks,
    ):
        client = APIClient()
        added = add_to_cart(client, product, 1, {}).json()
        item_id = added["cart"]["items"][0]["id"]

        with django_capture_on_commit_callbacks(execute=True):
            response = client.put(
                reverse("cart-item-detail", args=[item_id]),
                {"quantity": quantity},
                format="json",
                **storefront_headers(HTTP_X_CART_ID=added["cart"]["uuid"]),
            )

        assert response.status_code == status.HTTP_200_OK
        assert [
            event.custom_data.contents[0].quantity
            for event in sent_events(meta_send)
        ] == expected

    @pytest.mark.parametrize(
        "overrides",
        [{"HTTP_X_INTERNAL_TOKEN": None}, {"HTTP_X_CONSENT_ADS": None}],
        ids=["not-the-storefront", "no-consent"],
    )
    def test_the_add_still_works_and_queues_nothing(
        self,
        store,
        product,
        publish,
        overrides,
        django_capture_on_commit_callbacks,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = add_to_cart(
                APIClient(), product, 1, storefront_headers(**overrides)
            )

        assert response.status_code == status.HTTP_201_CREATED
        publish.assert_not_called()

    def test_a_whole_list_reports_nothing(
        self, store, product, publish, django_capture_on_commit_callbacks
    ):
        """A request has one event id, and Meta one event for it."""
        with django_capture_on_commit_callbacks(execute=True):
            response = APIClient().put(
                reverse("cart-item-list"),
                {"items": [{"product": product.pk, "quantity": 1}]},
                format="json",
                **storefront_headers(),
            )

        assert response.status_code == status.HTTP_200_OK
        publish.assert_not_called()

    def test_a_refused_add_reports_nothing(
        self, store, product, publish, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = add_to_cart(
                APIClient(), product, 999, storefront_headers()
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        publish.assert_not_called()
