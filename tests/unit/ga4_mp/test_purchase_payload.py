"""What ``ga4_mp`` posts for a paid order: the URL, the query and the exact
JSON body, with and without a session id, and what the log keeps of it.

``requests.post``, the HTTP call, is the only thing mocked.
"""

from __future__ import annotations

import pytest
from django.conf import settings

from core.order_event_log import EventStatus
from ga4_mp.models import Ga4MpEventLog
from ga4_mp.tasks import dispatch_purchase_event
from tests.unit.ga4_mp.conftest import (
    API_SECRET,
    CLIENT_ID,
    MEASUREMENT_ID,
    SESSION_ID,
    ga4_context,
    ga4_order,
    micros_ago,
)

pytestmark = pytest.mark.django_db


def _expected_body(order, paid_at, *, session_id=SESSION_ID):
    # Two units at 22.70 gross (24% VAT): line net 36.61, unit net 18.31,
    # value = 18.31 * 2 = 36.62.
    params = {
        "transaction_id": str(order.pk),
        "currency": "EUR",
        "value": 36.62,
        "tax": 9.66,
        "shipping": 3.63,
        "items": [
            {
                "item_id": str(order.items.get().product_id),
                "item_name": "Extra virgin olive oil",
                "price": 18.31,
                "quantity": 2,
            }
        ],
        "engagement_time_msec": 100,
    }
    if session_id:
        params["session_id"] = session_id
    return {
        "client_id": CLIENT_ID,
        "timestamp_micros": paid_at,
        "consent": {
            "ad_user_data": "GRANTED",
            "ad_personalization": "DENIED",
        },
        "events": [{"name": "purchase", "params": params}],
    }


def test_posts_the_exact_body_to_the_store_stream(ga4_store, post):
    order = ga4_order()
    paid_at = micros_ago(minutes=1)

    dispatch_purchase_event.run(order.pk, paid_at)

    post.assert_called_once_with(
        settings.GA4_MP_ENDPOINT,
        params={"measurement_id": MEASUREMENT_ID, "api_secret": API_SECRET},
        json=_expected_body(order, paid_at),
        timeout=settings.GA4_MP_TIMEOUT_SECONDS,
    )
    assert (
        settings.GA4_MP_ENDPOINT
        == "https://region1.google-analytics.com/mp/collect"
    )


def test_a_context_without_a_session_sends_none(ga4_store, post):
    context = ga4_context()
    del context["session_id"]
    order = ga4_order(metadata={"ga4": context})
    paid_at = micros_ago(minutes=1)

    dispatch_purchase_event.run(order.pk, paid_at)

    (_, kwargs) = post.call_args
    assert kwargs["json"] == _expected_body(order, paid_at, session_id=None)
    assert "session_id" not in kwargs["json"]["events"][0]["params"]


def test_consent_follows_the_context(ga4_store, post):
    order = ga4_order(
        metadata={
            "ga4": ga4_context(ad_user_data=False, ad_personalization=True)
        }
    )

    dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

    (_, kwargs) = post.call_args
    assert kwargs["json"]["consent"] == {
        "ad_user_data": "DENIED",
        "ad_personalization": "GRANTED",
    }


def test_the_log_row_is_sent_and_holds_no_browser_identifier(ga4_store, post):
    order = ga4_order()
    paid_at = micros_ago(minutes=1)

    dispatch_purchase_event.run(order.pk, paid_at)

    row = Ga4MpEventLog.objects.get(order=order)
    assert row.status == EventStatus.SENT
    assert row.http_status == 204
    assert row.error_message == ""
    expected = _expected_body(order, paid_at)
    del expected["client_id"]
    del expected["events"][0]["params"]["session_id"]
    assert row.payload == expected
