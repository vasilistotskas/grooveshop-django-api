"""The order's ad click id in the store admin: the change form's fields and
the export of the clicks."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation
from djmoney.money import Money

from order.enum.status import OrderStatus
from order.factories import OrderFactory
from order.models.order import Order
from pay_way.factories import PayWayFactory
from tenant.enum import TenantMembershipRole
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)

User = get_user_model()

pytestmark = pytest.mark.django_db

CLICK = {
    "gbraid": "0AAAAA-ios_click",
    "ad_user_data": True,
    "ad_personalization": False,
    "saved_at": "2026-03-04T10:15:00+00:00",
}
GCLID = {
    "gclid": "-Cj0KCQ_ab",
    "ad_user_data": False,
    "ad_personalization": False,
}
CONSENT_ONLY = {"ad_user_data": True, "ad_personalization": True}
FIELDS = ("Ad click ID", "Ad click ID type", "Ad click ID saved")


def _client(user) -> Client:
    client = Client()
    client.force_login(
        user, backend="tenant.auth_backends.PlatformStaffBackend"
    )
    return client


@pytest.fixture
def client():
    return _client(
        User.objects.create_superuser(
            username="boss", email="boss@example.com", password="x"
        )
    )


def _order(google_ads=None, **fields):
    metadata = {"ga4": {"client_id": "111.222"}}
    if google_ads is not None:
        metadata["google_ads"] = google_ads
    return OrderFactory(
        num_order_items=0,
        pay_way=PayWayFactory(),
        metadata=metadata,
        **fields,
    )


def _labels(client, order):
    response = client.get(reverse("admin:order_order_change", args=[order.pk]))
    assert response.status_code == 200
    with translation.override("en"):
        form = response.context["adminform"]
        return {
            str(field.field["label"]): str(field.contents())
            for fieldset in form
            for line in fieldset
            for field in line
            if field.is_readonly and str(field.field["label"]) in FIELDS
        }


def _export(client, orders):
    return client.post(
        reverse("admin:order_order_changelist"),
        {
            "action": "export_ad_clicks",
            "_selected_action": [o.pk for o in orders],
        },
    )


def _rows(response):
    assert response.status_code == 200
    text = response.content.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text)))


class TestChangeForm:
    def test_shows_the_click_id_its_type_and_when_it_was_saved(self, client):
        shown = _labels(client, _order(CLICK))

        assert list(shown) == list(FIELDS)
        assert "0AAAAA-ios_click" in shown["Ad click ID"]
        assert "gbraid" in shown["Ad click ID type"]
        assert "2026" in shown["Ad click ID saved"]

    @pytest.mark.parametrize("google_ads", [None, CONSENT_ONLY])
    def test_an_order_without_a_click_has_no_such_fields(
        self, client, google_ads
    ):
        assert _labels(client, _order(google_ads)) == {}


class TestExport:
    def test_a_row_holds_the_click_and_what_matches_it_alone(self, client):
        order = _order(
            CLICK,
            amount_due=Money("41.50", "EUR"),
            status=OrderStatus.DELIVERED,
        )
        # In winter time, two hours ahead of UTC.
        Order.objects.filter(pk=order.pk).update(
            created_at=datetime(2026, 3, 4, 10, 16, 30, tzinfo=UTC)
        )

        response = _export(client, [order])

        assert _rows(response) == [
            [
                "Αριθμός Παραγγελίας",
                "Ημερομηνία παραγγελίας",
                "Οφειλόμενο ποσό",
                "Νόμισμα",
                "Κατάσταση",
                "Αναγνωριστικό κλικ διαφήμισης",
                "Τύπος αναγνωριστικού κλικ",
                "Πότε αποθηκεύτηκε το αναγνωριστικό κλικ",
            ],
            [
                str(order.pk),
                "2026-03-04 12:16:30+0200",
                "41.50",
                "EUR",
                "Παραδόθηκε",
                "0AAAAA-ios_click",
                "gbraid",
                "2026-03-04 12:15:00+0200",
            ],
        ]
        assert response["Content-Disposition"] == (
            'attachment; filename="ad-clicks.csv"'
        )

    def test_only_the_selected_orders_with_a_click_are_written(self, client):
        first, second = _order(CLICK), _order(GCLID)
        _order(CLICK)  # not selected

        rows = _rows(
            _export(client, [second, _order(CONSENT_ONLY), first, _order(None)])
        )

        assert [(row[0], row[5], row[6]) for row in rows[1:]] == [
            (str(first.pk), "0AAAAA-ios_click", "gbraid"),
            # Exactly as stored, or the upload would not match it.
            (str(second.pk), "-Cj0KCQ_ab", "gclid"),
        ]
        # Saved before the order kept the time.
        assert rows[2][7] == ""

    def test_a_selection_without_a_click_says_so(self, client):
        response = _export(client, [_order(CONSENT_ONLY)])

        assert response.status_code == 302
        [message] = get_messages(response.wsgi_request)
        assert str(message) == (
            "Καμία από τις επιλεγμένες παραγγελίες δεν έχει αναγνωριστικό "
            "κλικ διαφήμισης."
        )

    def test_the_query_count_does_not_grow_with_the_orders(self, client):
        orders = [_order(CLICK)]
        _export(client, orders)  # warm per-request caches
        with CaptureQueriesContext(connection) as few:
            _export(client, orders)

        orders += [_order(CLICK) for _ in range(3)]
        _export(client, orders)
        with CaptureQueriesContext(connection) as many:
            _rows(_export(client, orders))

        assert len(many) == len(few)


def test_whoever_sees_the_order_source_sees_and_exports_the_click():
    """The lowest store role reads orders, so it reads both."""
    tenant = store_tenant("ad_clicks")
    previous = bind_store_tenant(tenant)
    try:
        client = _client(store_staff(tenant, role=TenantMembershipRole.STAFF))
        order = _order(CLICK)

        assert list(_labels(client, order)) == list(FIELDS)
        assert _rows(_export(client, [order]))[1][0] == str(order.pk)
    finally:
        unbind_store_tenant(previous)
