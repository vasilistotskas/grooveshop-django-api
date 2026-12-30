"""A save in the admin of an order, or of a carrier shipment, holds the
order's row lock from before the object is read to the commit, as the API's
``PUT``/``PATCH`` does, and a booked shipment cannot be moved to another
order.

The carrier paths take the order row (``shipping.locks``) before they write
a voucher or stamp a claim. The edit rules read the voucher
(``order.edit_rules``): a form judged without the lock could be written over
a voucher saved in between.
"""

from __future__ import annotations

from unittest.mock import patch

import psycopg
import pytest
from django.contrib.admin.options import InlineModelAdmin
from django.contrib.auth import get_user_model
from django.db import OperationalError, connection, transaction
from django.test import RequestFactory
from django.urls import reverse
from django.utils.text import capfirst
from django_tenants.utils import schema_context
from djmoney.money import Money

from admin import gone_sections
from order.admin.order import OrderAdmin
from order.factories.order import OrderFactory
from order.models.invoice import Invoice
from order.models.order import Order
from shipping.factories import ShippingProviderFactory
from shipping.interfaces import registered_providers
from shipping.models import ShippingProvider
from shipping_acs.admin.inlines import AcsShipmentOrderInline
from shipping_acs.admin.shipment import AcsShipmentAdmin
from shipping_acs.models import AcsShipment
from shipping_boxnow.admin.inlines import BoxNowShipmentOrderInline
from shipping_boxnow.admin.shipment import BoxNowShipmentAdmin
from shipping_boxnow.models import BoxNowShipment
from tests.utils.admin_forms import browser_posts, submit_change_page
from tests.utils.concurrency import in_thread
from tests.utils.orders import registered_admin, shipment_change_form
from tests.utils.store_settings import switch_store_settings
from tests.utils.voucher_states import add_shipment, order_with_voucher

#: Seconds a probing thread has to finish.
WAIT = 10

#: PostgreSQL's ``lock_not_available``: what ``NOWAIT`` answers.
LOCK_NOT_AVAILABLE = "55P03"


def _order_page(order):
    return (
        reverse("admin:order_order_change", args=[order.pk]),
        {"customer_notes": "Call before delivery"},
    )


def _told(inline: type[InlineModelAdmin], **entered: str) -> str:
    """The refusal of a courier's section that went with these entries."""
    columns = inline.model._meta
    return gone_sections.SECTION_GONE % {
        "section": inline.verbose_name_plural or columns.verbose_name_plural,
        "entered": ", ".join(
            f"{capfirst(columns.get_field(name).verbose_name)}: {typed}"
            for name, typed in entered.items()
        ),
    }


def _acs_page(order):
    shipment = AcsShipment.objects.get(order=order)
    return (
        reverse("admin:shipping_acs_acsshipment_change", args=[shipment.pk]),
        {"weight_grams": 700},
    )


def _boxnow_page(order):
    shipment = BoxNowShipment.objects.get(order=order)
    return (
        reverse(
            "admin:shipping_boxnow_boxnowshipment_change", args=[shipment.pk]
        ),
        {"weight_grams": 700},
    )


#: What each admin saves, the page it saves on and a change that save makes.
SAVES = {
    "order": (OrderAdmin, "acs", _order_page),
    "acs": (AcsShipmentAdmin, "acs", _acs_page),
    "boxnow": (BoxNowShipmentAdmin, "boxnow", _boxnow_page),
}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("save", SAVES)
def test_a_save_holds_the_orders_row_lock_until_it_commits(save, staff_client):
    """A mint takes the order row with ``NOWAIT`` here: it is refused while
    the form's related objects are being saved, in the save's own
    transaction, and gets it once the save has committed."""
    admin_class, carrier, page = SAVES[save]
    order = order_with_voucher(carrier, None)
    url, changes = page(order)
    schema = connection.schema_name
    during: list[BaseException] = []
    after: list[BaseException] = []
    probed: list[bool] = []

    def take_the_row_as_a_mint_does() -> None:
        with schema_context(schema), transaction.atomic():
            Order.objects.select_for_update(nowait=True).get(pk=order.pk)

    original = admin_class.save_related

    def save_related_with_a_probe(self, request, form, formsets, change):
        original(self, request, form, formsets, change)
        in_thread(take_the_row_as_a_mint_does, during).finish(WAIT)
        probed.append(True)

    with patch.object(admin_class, "save_related", save_related_with_a_probe):
        response = submit_change_page(staff_client, url, **changes)

    assert response.status_code == 302, response.status_code
    assert probed == [True]
    assert [type(error) for error in during] == [OperationalError]
    assert isinstance(during[0].__cause__, psycopg.Error)
    assert during[0].__cause__.sqlstate == LOCK_NOT_AVAILABLE
    in_thread(take_the_row_as_a_mint_does, after).finish(WAIT)
    assert after == []
    # The save the probe watched was written, not stopped at a refusal.
    if save == "order":
        order.refresh_from_db()
        assert order.customer_notes == "Call before delivery"
    else:
        model = AcsShipment if save == "acs" else BoxNowShipment
        assert model.objects.get(order=order).weight_grams == 700


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("save", SAVES)
def test_the_locks_are_taken_before_the_object_is_read(save, staff_client):
    """The order's row and its shipment's are held when the object is read,
    ahead of validation: a probe made as the admin reads the object is
    refused both."""
    admin_class, carrier, page = SAVES[save]
    order = order_with_voucher(carrier, None)
    url, changes = page(order)
    shipment_model = AcsShipment if carrier == "acs" else BoxNowShipment
    schema = connection.schema_name
    refused: dict[str, list[BaseException]] = {"order": [], "shipment": []}

    def take_the_order() -> None:
        with schema_context(schema), transaction.atomic():
            Order.objects.select_for_update(nowait=True).get(pk=order.pk)

    def take_the_shipment() -> None:
        with schema_context(schema), transaction.atomic():
            shipment_model.objects.select_for_update(nowait=True).get(
                order=order
            )

    original = admin_class.get_object

    def get_object_with_a_probe(self, request, object_id, from_field=None):
        in_thread(take_the_order, refused["order"]).finish(WAIT)
        in_thread(take_the_shipment, refused["shipment"]).finish(WAIT)
        return original(self, request, object_id, from_field)

    with patch.object(admin_class, "get_object", get_object_with_a_probe):
        response = submit_change_page(staff_client, url, **changes)

    assert response.status_code == 302, response.status_code
    for row, errors in refused.items():
        assert [type(error) for error in errors] == [OperationalError], row
        assert isinstance(errors[0].__cause__, psycopg.Error), row
        assert errors[0].__cause__.sqlstate == LOCK_NOT_AVAILABLE, row


def _stamp(model, order):
    """What a carrier path writes on the shipment while a form is open."""
    model.objects.filter(order=order).update(
        metadata={"staff_check_at": "2026-12-18T10:00:00+00:00"}
    )


@pytest.mark.django_db
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_shipment_page_saves_only_the_columns_it_changed(
    carrier, staff_client
):
    """The metadata is not on the form: a carrier path's write between the
    read and the save survives it."""
    _admin_class, _carrier, page = SAVES[carrier]
    model = AcsShipment if carrier == "acs" else BoxNowShipment
    admin_class = AcsShipmentAdmin if carrier == "acs" else BoxNowShipmentAdmin
    order = order_with_voucher(carrier, None)
    url, changes = page(order)
    original = admin_class.save_model

    def save_model_after_a_carrier_write(self, request, obj, form, change):
        _stamp(model, order)
        original(self, request, obj, form, change)

    with patch.object(
        admin_class, "save_model", save_model_after_a_carrier_write
    ):
        response = submit_change_page(staff_client, url, **changes)

    assert response.status_code == 302, response.status_code
    shipment = model.objects.get(order=order)
    assert shipment.weight_grams == 700
    assert shipment.metadata == {"staff_check_at": "2026-12-18T10:00:00+00:00"}


@pytest.mark.django_db
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_shipment_inline_saves_only_the_columns_it_changed(
    carrier, staff_client
):
    model = AcsShipment if carrier == "acs" else BoxNowShipment
    order = order_with_voucher(carrier, None)
    original = OrderAdmin.save_model

    def save_model_after_a_carrier_write(self, request, obj, form, change):
        original(self, request, obj, form, change)
        _stamp(model, order)

    with patch.object(
        OrderAdmin, "save_model", save_model_after_a_carrier_write
    ):
        response = submit_change_page(
            staff_client,
            reverse("admin:order_order_change", args=[order.pk]),
            inline_changes={"weight_grams": 700},
        )

    assert response.status_code == 302, response.status_code
    shipment = model.objects.get(order=order)
    assert shipment.weight_grams == 700
    assert shipment.metadata == {"staff_check_at": "2026-12-18T10:00:00+00:00"}


#: The money field each carrier's shipment forms show.
MONEY = {"acs": "cod_amount", "boxnow": "amount_to_be_collected"}
#: What a form can change about 10 EUR: both, or only the currency.
MONEY_CHANGES = [("20", "USD"), ("10", "USD")]


def _ten_euros(carrier):
    model = AcsShipment if carrier == "acs" else BoxNowShipment
    order = order_with_voucher(carrier, None)
    model.objects.filter(order=order).update(
        **{MONEY[carrier]: Money(10, "EUR")}
    )
    return model, order


@pytest.mark.django_db
@pytest.mark.parametrize(("amount", "currency"), MONEY_CHANGES)
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_shipment_page_saves_a_money_field_with_its_currency(
    carrier, amount, currency, staff_client
):
    field = MONEY[carrier]
    model, order = _ten_euros(carrier)
    _admin, _carrier, page = SAVES[carrier]
    url, _changes = page(order)

    response = submit_change_page(
        staff_client,
        url,
        **{f"{field}_0": amount, f"{field}_1": currency},
    )

    assert response.status_code == 302, response.status_code
    saved = getattr(model.objects.get(order=order), field)
    assert saved == Money(amount, currency)


@pytest.mark.django_db
@pytest.mark.parametrize(("amount", "currency"), MONEY_CHANGES)
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_shipment_inline_saves_a_money_field_with_its_currency(
    carrier, amount, currency, staff_client
):
    field = MONEY[carrier]
    model, order = _ten_euros(carrier)

    response = submit_change_page(
        staff_client,
        reverse("admin:order_order_change", args=[order.pk]),
        inline_changes={field: (amount, currency)},
    )

    assert response.status_code == 302, response.status_code
    saved = getattr(model.objects.get(order=order), field)
    assert saved == Money(amount, currency)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("model", "carrier", "state"),
    [
        (AcsShipment, "acs", "live"),
        (BoxNowShipment, "boxnow", "live"),
        (AcsShipment, "acs", None),
        (BoxNowShipment, "boxnow", None),
    ],
)
def test_a_shipment_cannot_be_moved_to_another_order(model, carrier, state):
    """The lock finds the voucher through the order's shipment: a booked
    shipment moved to an order that has none would unlock the first and
    lock nothing."""
    order = order_with_voucher(carrier, state)
    other = OrderFactory(num_order_items=0)
    shipment = model.objects.get(order=order)

    form = shipment_change_form(shipment, order=other.pk)

    assert "order" not in form.fields
    assert form.is_valid(), form.errors
    form.save()
    shipment.refresh_from_db()
    assert shipment.order_id == order.pk


@pytest.mark.django_db
@pytest.mark.parametrize("model", [AcsShipment, BoxNowShipment])
def test_a_new_shipment_names_its_order(model):
    shipment_admin = registered_admin(model)
    request = RequestFactory().get("/")
    request.user = get_user_model()(id=1, username="staff", is_superuser=True)

    assert "order" not in shipment_admin.get_readonly_fields(request, None)
    assert "order" in shipment_admin.get_readonly_fields(
        request, model(order_id=1)
    )


@pytest.mark.django_db
@pytest.mark.parametrize("before", ["acs", None])
def test_an_untouched_section_follows_the_courier(staff_client, before):
    order = order_with_voucher(before, None)
    url, changes = _order_page(order)
    page = browser_posts(staff_client.get(url))
    other = ShippingProvider.objects.get(code="boxnow")
    Order.objects.filter(pk=order.pk).update(shipping_provider=other)

    assert staff_client.post(url, {**page, **changes}).status_code == 302
    order.refresh_from_db()
    assert order.shipping_provider == other
    assert order.customer_notes == changes["customer_notes"]


@pytest.mark.django_db
def test_the_same_courier_save_twice(staff_client):
    order = order_with_voucher("acs", None)
    url, changes = _order_page(order)
    page = browser_posts(staff_client.get(url))
    other = ShippingProvider.objects.get(code="boxnow")
    post = {**page, **changes, "shipping_provider": other.pk}
    assert staff_client.post(url, post).status_code == 302
    assert staff_client.post(url, post).status_code == 302
    order.refresh_from_db()
    assert order.shipping_provider == other


@pytest.mark.django_db
@pytest.mark.parametrize("after", ["boxnow", None])
def test_an_edit_of_a_section_that_went_away(staff_client, after):
    order = order_with_voucher("acs", None)
    url, changes = _order_page(order)
    page = browser_posts(staff_client.get(url))
    other = ShippingProvider.objects.get(code=after) if after else None
    Order.objects.filter(pk=order.pk).update(shipping_provider=other)
    if other:
        add_shipment(order, after, None)
        BoxNowShipment.objects.filter(order=order).update(weight_grams=876)

    refused = staff_client.post(
        url, {**page, **changes, "acs_shipment-0-weight_grams": "4321"}
    )
    assert refused.status_code == 200
    assert all(
        inline.formset.non_form_errors() == []
        for inline in refused.context["inline_admin_formsets"]
    )
    form = refused.context["adminform"].form
    assert [error.code for error in form.non_field_errors().as_data()] == [
        "section_gone"
    ]
    assert form.non_field_errors() == [
        _told(AcsShipmentOrderInline, weight_grams="4321")
    ]
    order.refresh_from_db()
    assert order.customer_notes != changes["customer_notes"]
    retry = browser_posts(refused)
    assert retry["customer_notes"] == [changes["customer_notes"]]
    if other:
        assert retry["boxnow_shipment-0-weight_grams"] == ["876"]
    assert staff_client.post(url, retry).status_code == 302
    order.refresh_from_db()
    assert order.shipping_provider == other
    assert order.customer_notes == changes["customer_notes"]
    assert AcsShipment.objects.get(order=order).weight_grams == 500
    if other:
        assert BoxNowShipment.objects.get(order=order).weight_grams == 876


@pytest.mark.django_db
def test_a_new_section_with_a_live_voucher(staff_client):
    order = order_with_voucher("acs", None)
    url, changes = _order_page(order)
    page = browser_posts(staff_client.get(url))
    other = ShippingProvider.objects.get(code="boxnow")
    Order.objects.filter(pk=order.pk).update(shipping_provider=other)
    add_shipment(order, "boxnow", "live")
    refused = staff_client.post(
        url, {**page, **changes, "street": "New street"}
    )
    assert refused.status_code == 200
    assert all(
        inline.formset.non_form_errors() == []
        for inline in refused.context["inline_admin_formsets"]
    )
    form = refused.context["adminform"].form
    assert [error.code for error in form.errors.as_data()["street"]] == [
        "order_field_locked"
    ]
    assert browser_posts(refused)["boxnow_shipment-INITIAL_FORMS"] == ["1"]


@pytest.mark.django_db
@pytest.mark.parametrize("reason", ["receipt", "setting"])
def test_a_new_receipt_section(staff_client, reason):
    switch_store_settings(MYDATA_ENABLED=False)
    order = order_with_voucher(None, None)
    url, changes = _order_page(order)
    page = browser_posts(staff_client.get(url))
    assert "receipts-TOTAL_FORMS" not in page
    if reason == "setting":
        switch_store_settings(MYDATA_ENABLED=True)
    else:
        Invoice.objects.create(
            order=order,
            invoice_number="INV-2026-000001",
            issue_date="2026-03-15",
        )
    assert "receipts-TOTAL_FORMS" in browser_posts(staff_client.get(url))
    assert staff_client.post(url, {**page, **changes}).status_code == 302
    order.refresh_from_db()
    assert order.customer_notes == changes["customer_notes"]


@pytest.mark.django_db
def test_the_section_changes_only_when_the_courier_has_one(staff_client):
    order = order_with_voucher(None, None)
    first, second = ShippingProviderFactory.create_batch(2)
    Order.objects.filter(pk=order.pk).update(shipping_provider=first)
    url, changes = _order_page(order)
    page = browser_posts(staff_client.get(url))
    Order.objects.filter(pk=order.pk).update(shipping_provider=second)
    assert staff_client.post(url, {**page, **changes}).status_code == 302
    order.refresh_from_db()
    assert order.shipping_provider == second
    other = ShippingProvider.objects.get(code="boxnow")
    Order.objects.filter(pk=order.pk).update(shipping_provider=other)
    add_shipment(order, "boxnow", None)
    with patch.object(
        BoxNowShipmentOrderInline, "has_change_permission", return_value=False
    ):
        assert staff_client.post(url, {**page, **changes}).status_code == 302
    order.refresh_from_db()
    assert order.shipping_provider == other


@pytest.mark.django_db
@pytest.mark.parametrize("old_page", [True, False])
def test_a_new_section_beside_a_courier_conflict(staff_client, old_page):
    order = order_with_voucher("boxnow", None)
    url, changes = _order_page(order)
    page = browser_posts(staff_client.get(url))
    if old_page:
        page = {
            name: v for name, v in page.items() if not name.endswith("_shown")
        }
    other = ShippingProvider.objects.get(code="acs")
    Order.objects.filter(pk=order.pk).update(shipping_provider=other)
    add_shipment(order, "acs", None)
    refused = staff_client.post(
        url,
        {
            **page,
            **changes,
            "shipping_provider": "",
            "boxnow_shipment-0-locker_external_id": "locker-4321",
        },
    )
    assert refused.status_code == 200
    form = refused.context["adminform"].form
    assert [
        error.code for error in form.errors.as_data()["shipping_provider"]
    ] == ["moved"]
    assert form.non_field_errors() == [
        _told(BoxNowShipmentOrderInline, locker_external_id="locker-4321")
    ]
    retry = browser_posts(refused)
    assert retry["shipping_provider"] == [str(other.pk)]
    assert retry["acs_shipment-0-weight_grams"] == ["500"]
    assert staff_client.post(url, retry).status_code == 302


@pytest.mark.django_db
def test_a_gone_section_quotes_only_the_staff_edits(staff_client):
    model, order = _ten_euros("acs")
    url, changes = _order_page(order)
    page = browser_posts(staff_client.get(url))
    Order.objects.filter(pk=order.pk).update(shipping_provider=None)
    model.objects.filter(order=order).update(weight_grams=876)
    refused = staff_client.post(
        url,
        {
            **page,
            **changes,
            "acs_shipment-0-cod_amount_0": "42",
            "acs_shipment-0-station_destination_external_id": "<station>",
        },
    )
    assert refused.status_code == 200
    form = refused.context["adminform"].form
    assert form.non_field_errors() == [
        _told(
            AcsShipmentOrderInline,
            station_destination_external_id="<station>",
            cod_amount="42 EUR",
        )
    ]
    assert b"&lt;station&gt;" in refused.content
    assert b"<station>" not in refused.content
    assert staff_client.post(url, browser_posts(refused)).status_code == 302
    shipment = model.objects.get(order=order)
    assert shipment.weight_grams == 876
    assert shipment.cod_amount == Money(10, "EUR")


@pytest.mark.django_db
def test_a_section_shown_to_read_goes_without_a_word(staff_client):
    """Nobody could type in it: its boxes were not on the page."""
    order = order_with_voucher("acs", None)
    url, changes = _order_page(order)
    with (
        patch.object(
            AcsShipmentOrderInline, "has_change_permission", return_value=False
        ),
        patch.object(
            AcsShipmentOrderInline, "has_delete_permission", return_value=False
        ),
    ):
        page = browser_posts(staff_client.get(url))
        assert "acs_shipment-TOTAL_FORMS" in page
        assert "acs_shipment-0-_shown" not in page
    Order.objects.filter(pk=order.pk).update(shipping_provider=None)

    assert staff_client.post(url, {**page, **changes}).status_code == 302
    order.refresh_from_db()
    assert order.customer_notes == changes["customer_notes"]


@pytest.mark.django_db
def test_every_section_an_order_can_show_is_a_possible_one(rf, admin_user):
    request = rf.get("/")
    request.user = admin_user
    order_admin = registered_admin(Order)
    assert isinstance(order_admin, OrderAdmin)
    possible = set(order_admin.possible_inlines())
    couriers = [carrier.code for carrier in registered_providers()]
    assert couriers
    for code in couriers:
        provider = ShippingProvider.objects.get(code=code)
        order = OrderFactory(shipping_provider=provider, num_order_items=0)
        assert set(order_admin.get_inlines(request, order)) <= possible


@pytest.mark.django_db
def test_a_gone_section_reads_a_number_as_the_page_did(staff_client):
    """10,00 is the 10.00 that the shipment holds: nothing is lost."""
    _model, order = _ten_euros("acs")
    url, changes = _order_page(order)
    page = browser_posts(staff_client.get(url))
    Order.objects.filter(pk=order.pk).update(shipping_provider=None)

    saved = staff_client.post(
        url, {**page, **changes, "acs_shipment-0-cod_amount_0": "10,00"}
    )

    assert saved.status_code == 302
