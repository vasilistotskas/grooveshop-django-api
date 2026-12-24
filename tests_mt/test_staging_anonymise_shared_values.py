"""``staging_anonymise`` where one value stands in several places.

A store's owner is also its customer, an operator shops at a store, a cart's
bearer UUID is copied into the stock log and the carrier's payloads, and ACS
answers with names under keys of its own. Each made a refresh refuse a
database whose rules were otherwise complete. What staging keeps on purpose
(the store's own mailbox, an operator's phone) must pass; everything else must
be replaced, and an original in a column no rule names must still be refused
(``test_staging_anonymise.py``).
"""

from __future__ import annotations

import uuid

import pytest
from django.core.management import call_command
from django.db import connection
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)
from extra_settings.models import Setting

from builder.models import BuilderDocument
from cart.factories.cart import CartFactory
from core.cache.models import CachePurgeLog
from devtools.anonymise import fakes
from order.factories.order import OrderFactory
from order.models import Order
from order.models.stock_log import StockLog
from page_config.models import ContentPage, LegalDocumentVersion
from product.factories.product import ProductFactory
from shipping_acs.factories import AcsShipmentFactory, AcsTrackingEventFactory
from shipping_acs.models import (
    AcsApiCall,
    AcsCodPayout,
    AcsShipment,
    AcsTrackingEvent,
)
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.models import BoxNowShipment
from tenant.models import Tenant
from user.factories.account import UserAccountFactory
from user.models import UserAccount

pytestmark = pytest.mark.django_db

OWNER_EMAIL = "owner@real-store.example"
OWNER_NAME = ("Eleni", "Storeowner")
OPERATOR_PHONE = "+306955598765"
BUYER = ("Petros", "Realbuyer")
BUYER_NAME = " ".join(BUYER)


@pytest.fixture(autouse=True)
def staging(settings):
    settings.SYSTEM_ENV = "staging"


def _everything(schema: str) -> str:
    """Every row of every table of ``schema``, as text."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_type = 'BASE TABLE' AND table_schema = %s",
            [schema],
        )
        body = []
        for (table,) in cursor.fetchall():
            cursor.execute(
                f'SELECT to_jsonb(t)::text FROM "{schema}"."{table}" t'
            )
            body.extend(row[0] for row in cursor.fetchall())
    return " ".join(body)


def test_the_stores_own_identity_is_no_leak_when_its_owner_is_a_customer(
    mt_tenant,
):
    owner_name = " ".join(OWNER_NAME)
    with schema_context(get_public_schema_name()):
        Tenant.objects.filter(pk=mt_tenant.pk).update(
            owner_email=OWNER_EMAIL,
            contact_email=OWNER_EMAIL,
            from_email=OWNER_EMAIL,
        )
        # A history row of it.
        Tenant.objects.get(pk=mt_tenant.pk).save()
    text = f"{owner_name}, {OWNER_EMAIL}"
    with tenant_context(mt_tenant):
        customer = UserAccountFactory(
            email=OWNER_EMAIL,
            first_name=OWNER_NAME[0],
            last_name=OWNER_NAME[1],
            image=None,
        )
        for name, value in (
            ("INVOICE_SELLER_NAME", owner_name),
            ("CONTACT_EMAIL", OWNER_EMAIL),
        ):
            Setting.objects.update_or_create(
                name=name,
                defaults={
                    "value_type": Setting.TYPE_STRING,
                    "value_string": value,
                },
            )
        page = ContentPage.objects.create(slug="anonymise-privacy")
        legal = LegalDocumentVersion.objects.create(
            page=page, language_code="el", body=text, content_hash="0" * 64
        )
        document = BuilderDocument.objects.create(
            key="anonymise-contact", draft={"text": text}
        )

    call_command("staging_anonymise")

    with schema_context(get_public_schema_name()):
        store = Tenant.objects.get(pk=mt_tenant.pk)
        assert store.contact_email == OWNER_EMAIL
        assert store.from_email == OWNER_EMAIL
        assert store.owner_email.endswith("@staging.invalid")
    with tenant_context(mt_tenant):
        legal.refresh_from_db()
        document.refresh_from_db()
        customer.refresh_from_db()
        assert legal.body == text
        assert document.draft == {"text": text}
        assert customer.email.endswith("@staging.invalid")
        assert customer.last_name != OWNER_NAME[1]


def test_an_operator_who_shops_at_a_store_keeps_only_the_operator_account(
    mt_tenant,
):
    with schema_context(get_public_schema_name()):
        operator = UserAccountFactory(
            email="operator@platform.example",
            phone=OPERATOR_PHONE,
            is_staff=True,
            image=None,
        )
        purge = CachePurgeLog.objects.create(
            actor=operator, actor_email=operator.email
        )
    with tenant_context(mt_tenant):
        shopper = UserAccountFactory(
            email="operator@platform.example", phone=OPERATOR_PHONE, image=None
        )

    call_command("staging_anonymise")

    with schema_context(get_public_schema_name()):
        operator.refresh_from_db()
        purge.refresh_from_db()
        assert str(operator.phone) == OPERATOR_PHONE
        assert purge.actor_email == "operator@platform.example"
    with tenant_context(mt_tenant):
        shopper.refresh_from_db()
        assert str(shopper.phone) != OPERATOR_PHONE
        assert shopper.email.endswith("@staging.invalid")


def test_a_former_operators_address_leaves_the_purge_log(mt_tenant):
    with schema_context(get_public_schema_name()):
        former = UserAccountFactory(
            email="former@platform.example", is_staff=False, image=None
        )
        linked = CachePurgeLog.objects.create(
            actor=former, actor_email=former.email
        )
        # The account is gone: only the copied address is left.
        orphan = CachePurgeLog.objects.create(actor_email=former.email)
        system = CachePurgeLog.objects.create(actor_email="")

    call_command("staging_anonymise")

    with schema_context(get_public_schema_name()):
        former.refresh_from_db()
        assert former.email.endswith("@staging.invalid")
        linked.refresh_from_db()
        orphan.refresh_from_db()
        system.refresh_from_db()
        assert linked.actor_email == former.email
        assert orphan.actor_email.endswith("@staging.invalid")
        assert system.actor_email == ""


def test_a_bearer_uuid_is_replaced_wherever_it_was_copied(mt_tenant):
    with tenant_context(mt_tenant):
        cart = CartFactory(is_guest=True)
        order = OrderFactory(user=None, num_order_items=0)
        Order.objects.filter(pk=order.pk).update(
            payment_id=f"offline_{order.uuid}"
        )
        log = StockLog.objects.create(
            product=ProductFactory(num_images=0, num_reviews=0),
            operation_type=StockLog.OPERATION_RESERVE,
            quantity_delta=-1,
            stock_before=2,
            stock_after=1,
            reason=f"Stock reserved for session {cart.uuid}",
        )
        reference = {"Reference_Key1": "77", "Reference_Key2": str(order.uuid)}
        shipment = AcsShipmentFactory(
            order=order, metadata={"create_request": reference}
        )
        call = AcsApiCall.objects.create(
            alias="ACS_Create_Voucher",
            duration_ms=1,
            outcome="ok",
            request_params=reference,
        )
        payout = AcsCodPayout.objects.create(
            voucher_no="7200000009",
            customer_ref_no_1="77",
            customer_ref_no_2=str(order.uuid),
            raw_payload={"Customer_RefNo_2": str(order.uuid)},
        )

    call_command("staging_anonymise")

    cart_twin = str(fakes.remap_uuid(cart.uuid))
    order_twin = str(fakes.remap_uuid(order.uuid))
    with tenant_context(mt_tenant):
        log.refresh_from_db()
        assert log.reason == f"Stock reserved for session {cart_twin}"
        order = Order.objects.get(pk=order.pk)
        assert order.uuid == uuid.UUID(order_twin)
        assert order.payment_id == f"offline_{order_twin}"
        twins = {"Reference_Key1": "77", "Reference_Key2": order_twin}
        shipment = AcsShipment.objects.get(pk=shipment.pk)
        assert shipment.metadata == {"create_request": twins}
        call.refresh_from_db()
        assert call.request_params == twins
        payout.refresh_from_db()
        assert payout.customer_ref_no_1 == "77"
        assert payout.customer_ref_no_2 == order_twin
        assert payout.raw_payload == {"Customer_RefNo_2": order_twin}


def test_a_name_the_carrier_wrote_is_replaced(mt_tenant):
    """Under ACS's own keys, in a courier's note, and in the start of an
    answer too long to keep, which is stored as plain text."""
    with tenant_context(mt_tenant):
        order = OrderFactory(
            user=None,
            first_name=BUYER[0],
            last_name=BUYER[1],
            num_order_items=0,
        )
        event = AcsTrackingEventFactory(
            shipment=AcsShipmentFactory(order=order),
            notes=f"Παραλήπτης: {BUYER_NAME.upper()}",
            raw_payload={"checkpoint_notes": BUYER_NAME.upper()},
        )
        calls = [
            AcsApiCall.objects.create(
                alias="ACS_Trackingsummary",
                duration_ms=1,
                outcome="ok",
                response=response,
            )
            for response in (
                {"rows": [{"recipient": "Never Ordered", "delivery_flag": 1}]},
                {"_truncated": True, "preview": f'[{{"x": "{BUYER_NAME}"}}]'},
            )
        ]
        payout = AcsCodPayout.objects.create(
            voucher_no="7200000010",
            parcel_sender=BUYER_NAME,
            raw_payload={"Parcel_Sender": BUYER_NAME, "POD": "7200000010"},
        )

    call_command("staging_anonymise")

    with tenant_context(mt_tenant):
        body = _everything(mt_tenant.schema_name).casefold()
        assert BUYER[1].casefold() not in body
        assert "never ordered" not in body
        event = AcsTrackingEvent.objects.get(pk=event.pk)
        assert event.notes
        for call in calls:
            call.refresh_from_db()
        assert calls[0].response["rows"][0]["delivery_flag"] == 1
        assert calls[1].response["_truncated"] is True
        payout.refresh_from_db()
        assert payout.raw_payload["POD"] == "7200000010"


def test_a_shipments_metadata_loses_what_erasure_clears(mt_tenant):
    """The customer's note to the courier, typed text no key or shape marks."""
    note = "third bell from the top"
    with tenant_context(mt_tenant):
        order = OrderFactory(user=None, num_order_items=0)
        acs = AcsShipmentFactory(
            order=order,
            metadata={
                "cancel_reason": note,
                "create_request": {"Delivery_Notes": note, "Weight": 1},
            },
        )
        boxnow = BoxNowShipmentFactory(
            order=order,
            metadata={"create_request": {"description": note, "items": 1}},
        )

    call_command("staging_anonymise")

    with tenant_context(mt_tenant):
        acs = AcsShipment.objects.get(pk=acs.pk)
        boxnow = BoxNowShipment.objects.get(pk=boxnow.pk)
        assert acs.metadata == {"create_request": {"Weight": 1}}
        assert boxnow.metadata == {"create_request": {"items": 1}}


def test_a_customer_named_like_a_generated_person_fails_nothing(mt_tenant):
    """The fakes are common Greek names. A payload given one must not read
    as the real customer who has the same."""
    with tenant_context(mt_tenant):
        call = AcsApiCall.objects.create(
            alias="ACS_Create_Voucher",
            duration_ms=1,
            outcome="ok",
            request_params={"Recipient_Name": "Somebody Else"},
        )
        fake = fakes.person(f"shipping_acs.AcsApiCall:{call.pk}")
        customer = UserAccountFactory(
            first_name=fake.first_name, last_name=fake.last_name, image=None
        )

    call_command("staging_anonymise")

    with tenant_context(mt_tenant):
        call.refresh_from_db()
        assert call.request_params == {"Recipient_Name": fake.full_name}
        assert UserAccount.objects.get(pk=customer.pk).email != customer.email
