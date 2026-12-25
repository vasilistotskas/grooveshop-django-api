"""``staging_anonymise`` replaces everything it does not name as kept.

What staging keeps (an operator's account, the store's legal name, a shared
demo login) is no leak where no rule covers a column. It is no licence either:
a real visitor's data next to it goes, and the kept value itself is rewritten
wherever a rule covers the column. The other half, what must stay, is in
``test_staging_anonymise_shared_values.py``.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from allauth.account.models import EmailAddress
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.utils import timezone
from django_tenants.utils import (
    get_public_schema_name,
    schema_context,
    tenant_context,
)
from djmoney.money import Money
from extra_settings.models import Setting

from blog.models import BlogAuthor
from contact.models import Contact, ContactAttachment
from devtools.anonymise import fakes
from order.enum.payment_transaction import PaymentTransactionKind
from order.factories.order import OrderFactory
from order.models import Order
from order.models.history import OrderHistory
from order.models.invoice import Invoice
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.models.stock_log import StockLog
from page_config.models import ContentPage, LegalDocumentVersion
from product.factories.product import ProductFactory
from shipping_acs.models import AcsApiCall
from shipping_acs.observability import cap
from shipping_boxnow.factories import BoxNowShipmentFactory
from shipping_boxnow.models import BoxNowShipment
from user.factories.account import UserAccountFactory
from user.models import UserAccount

pytestmark = pytest.mark.django_db

DEMO_EMAIL = "shopper@demo.example"
VISITOR = {
    "first_name": "Maria",
    "last_name": "Realvisitor",
    "email": "maria@visitor.example",
    "phone": "+306955511122",
    "street": "Realstreet",
}
THIRD_PARTY = ("Eleni", "Thirdparty", "eleni@third.example", "+306955512388")
OWNER = ("Eleni", "Storeowner")
OPERATOR = ("Nikos", "Realoperator")
REASON = "I am in hospital, ward 7, Realstreet 12"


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
    return " ".join(body).casefold()


def _left(schema: str, *originals: str) -> list[str]:
    body = _everything(schema)
    return [value for value in originals if value.casefold() in body]


def _setting(name: str, **value: object) -> None:
    ((column, _),) = value.items()
    Setting.objects.update_or_create(
        name=name,
        defaults={"value_type": column.removeprefix("value_"), **value},
    )


def _stock_log(reason: str, order: Order | None = None) -> StockLog:
    return StockLog.objects.create(
        product=ProductFactory(num_images=0, num_reviews=0),
        order=order,
        operation_type=StockLog.OPERATION_RESERVE,
        quantity_delta=-1,
        stock_before=2,
        stock_after=1,
        reason=reason,
    )


def _demo_login(**profile: object) -> UserAccount:
    _setting("DEMO_ACCOUNT_ENABLED", value_bool=True)
    _setting("DEMO_ACCOUNT_EMAIL", value_email=DEMO_EMAIL)
    return UserAccountFactory(email=DEMO_EMAIL, image=None, **profile)


@pytest.fixture
def demo_order(mt_tenant, mt_tenant_b) -> Order:
    """A visitor's order placed with the shared login, its note naming someone
    else; both people are customers of the second store."""
    first, last, email, phone = THIRD_PARTY
    with tenant_context(mt_tenant):
        order = OrderFactory(
            user=_demo_login(),
            customer_notes=f"ask {first} {last} {phone[3:]} {email}",
            num_order_items=0,
            **VISITOR,
        )
    with tenant_context(mt_tenant_b):
        UserAccountFactory(
            first_name=first, last_name=last, email=email, phone=phone
        )
        UserAccountFactory(
            **{k: v for k, v in VISITOR.items() if k != "street"}
        )
    return order


def test_an_order_placed_with_a_shared_demo_login_is_replaced(
    demo_order, mt_tenant, mt_tenant_b
):
    first, last, email, phone = THIRD_PARTY
    with tenant_context(mt_tenant_b):
        log = _stock_log(f"for Maria Realvisitor, asked {first} {last}")

    call_command("staging_anonymise")

    originals = (
        *(VISITOR[k] for k in ("last_name", "email", "street")),
        VISITOR["phone"][3:],
        last,
        email,
        phone[3:],
    )
    assert _left(mt_tenant.schema_name, *originals) == []
    assert _left(mt_tenant_b.schema_name, *originals) == []
    with tenant_context(mt_tenant):
        order = Order.objects.get(pk=demo_order.pk)
        assert order.email.endswith("@staging.invalid")
        assert order.user_id == demo_order.user_id
    with tenant_context(mt_tenant_b):
        log.refresh_from_db()
        name = fakes.person(f"order.StockLog:{log.pk}").full_name
        assert log.reason == f"for {name}, asked {name}"


def test_a_person_named_in_a_demo_order_is_still_a_leak_elsewhere(
    demo_order, mt_tenant_b
):
    first, last, email, phone = THIRD_PARTY
    with tenant_context(mt_tenant_b):
        page = ContentPage.objects.create(slug="anonymise-demo-leak")
        LegalDocumentVersion.objects.create(
            page=page,
            language_code="el",
            body=f"{first} {last}, {email}, {phone}",
            content_hash="0" * 64,
        )

    with pytest.raises(CommandError) as refused:
        call_command("staging_anonymise")

    message = str(refused.value)
    for kind in ("email", "name", "phone"):
        assert f"legaldocumentversion.body ({kind}) x1" in message
    with tenant_context(mt_tenant_b):
        assert UserAccount.objects.filter(email=email).exists()


def test_a_shared_demo_login_keeps_its_sign_in_and_not_its_profile(mt_tenant):
    """Its password is on the login page: what the profile holds may be what a
    visitor typed there."""
    with tenant_context(mt_tenant):
        demo = _demo_login(
            first_name=VISITOR["first_name"],
            last_name=VISITOR["last_name"],
            phone=VISITOR["phone"],
            bio="third bell from the top",
        )
        published = EmailAddress.objects.create(
            user=demo, email=DEMO_EMAIL, primary=True, verified=True
        )
        added = EmailAddress.objects.create(
            user=demo, email=VISITOR["email"], primary=False, verified=False
        )

    call_command("staging_anonymise")

    assert (
        _left(
            mt_tenant.schema_name,
            VISITOR["last_name"],
            VISITOR["phone"][3:],
            VISITOR["email"],
            "third bell",
        )
        == []
    )
    with tenant_context(mt_tenant):
        kept = UserAccount.objects.get(pk=demo.pk)
        assert (kept.email, kept.password) == (DEMO_EMAIL, demo.password)
        published.refresh_from_db()
        added.refresh_from_db()
        assert published.email == DEMO_EMAIL
        assert added.email.endswith("@staging.invalid")


def test_a_typed_cancel_reason_goes_with_every_copy_of_it(mt_tenant):
    """The refund, the ledger, the stock log and the history repeat it."""
    copy = f"canceled: {REASON}"
    amount = Money(Decimal("5.00"), "EUR")
    with tenant_context(mt_tenant):
        order = OrderFactory(user=None, num_order_items=0)
        Order.objects.filter(pk=order.pk).update(
            metadata={
                "cancellation": {"reason": REASON, "canceled_by": 7},
                "checkout_fingerprint": {"address": "9f3c2b", "lines": {}},
                "refunds": [{"reason": copy}],
            }
        )
        log = _stock_log(f"Order {order.pk} {copy}", order)
        attempt = RefundAttempt.objects.create(
            order=order, kind="STORED_VALUE", amount=amount, reason=copy
        )
        ledger = PaymentTransaction.objects.create(
            order=order,
            kind=PaymentTransactionKind.CHARGE,
            provider="stripe",
            provider_reference="pi_anonymise",
            amount=amount,
            description=copy,
        )
        history = OrderHistory.objects.create(
            order=order,
            change_type="REFUND",
            new_value={"amount": "5.00", "reason": copy},
        )

    call_command("staging_anonymise")

    assert _left(mt_tenant.schema_name, "I am in hospital", "ward 7") == []
    with tenant_context(mt_tenant):
        cut = "canceled: [deleted]"
        assert Order.objects.get(pk=order.pk).metadata == {
            "cancellation": {"canceled_by": 7},
            "refunds": [{"reason": cut}],
        }
        for row in (log, attempt, ledger, history):
            row.refresh_from_db()
        assert log.reason == f"Order {order.pk} {cut}"
        assert attempt.reason == cut
        assert ledger.description == cut
        assert history.new_value == {"amount": "5.00", "reason": cut}


def test_the_start_of_an_answer_too_long_to_store_is_removed(mt_tenant):
    """Cut JSON kept as one string: no key says an address is in it."""
    recipient = {
        "recipient": "Never Ordered",
        "address": "Realstreet 12",
        "city": "Realtown",
    }
    stub = cap({"rows": [recipient] * 20}, 200)
    assert "Realtown" in stub["preview"]
    with tenant_context(mt_tenant):
        call = AcsApiCall.objects.create(
            alias="ACS_Trackingsummary",
            duration_ms=1,
            outcome="ok",
            request_params=stub,
            response=stub,
        )

    call_command("staging_anonymise")

    left = {"_truncated": True, "_size_bytes": stub["_size_bytes"]}
    with tenant_context(mt_tenant):
        call.refresh_from_db()
        assert call.request_params == left
        assert call.response == left


def test_a_store_owners_name_is_replaced_in_another_stores_log(
    mt_tenant, mt_tenant_b
):
    owner = " ".join(OWNER)
    with tenant_context(mt_tenant):
        _setting("INVOICE_SELLER_NAME", value_string=owner)
    with tenant_context(mt_tenant_b):
        UserAccountFactory(first_name=OWNER[0], last_name=OWNER[1])
        log = _stock_log(f"Returned by {owner}")

    call_command("staging_anonymise")

    with tenant_context(mt_tenant):
        setting = Setting.objects.get(name="INVOICE_SELLER_NAME")
        assert setting.value_string == owner
    with tenant_context(mt_tenant_b):
        log.refresh_from_db()
        name = fakes.person(f"order.StockLog:{log.pk}").full_name
        assert log.reason == f"Returned by {name}"


def test_an_operators_name_is_replaced_in_a_stores_log(mt_tenant):
    operator = " ".join(OPERATOR)
    first, last = OPERATOR
    with schema_context(get_public_schema_name()):
        account = UserAccountFactory(
            first_name=first, last_name=last, is_staff=True, image=None
        )
    with tenant_context(mt_tenant):
        UserAccountFactory(first_name=first, last_name=last)
        log = _stock_log(f"Returned by {operator}")

    call_command("staging_anonymise")

    with schema_context(get_public_schema_name()):
        account.refresh_from_db()
        assert account.full_name == operator
    assert _left(mt_tenant.schema_name, last) == []
    with tenant_context(mt_tenant):
        log.refresh_from_db()
        name = fakes.person(f"order.StockLog:{log.pk}").full_name
        assert log.reason == f"Returned by {name}"


def test_a_customer_named_like_a_fake_is_replaced_in_a_log(mt_tenant):
    with tenant_context(mt_tenant):
        # An account whose fake person has the name of another customer.
        other = UserAccountFactory(first_name="Some", last_name="Body")
        fake = fakes.person(f"user:{other.pk}")
        UserAccountFactory(first_name=fake.first_name, last_name=fake.last_name)
        log = _stock_log(f"Returned by {fake.full_name}")

    call_command("staging_anonymise")

    with tenant_context(mt_tenant):
        log.refresh_from_db()
        name = fakes.person(f"order.StockLog:{log.pk}").full_name
        assert name != fake.full_name
        assert log.reason == f"Returned by {name}"


def test_an_order_uuid_written_without_dashes_is_replaced(mt_tenant):
    with tenant_context(mt_tenant):
        order = OrderFactory(user=None, num_order_items=0)
        log = _stock_log(f"Reserved for {order.uuid.hex}")

    call_command("staging_anonymise")

    with tenant_context(mt_tenant):
        log.refresh_from_db()
        assert log.reason == f"Reserved for {fakes.remap_uuid(order.uuid).hex}"


def test_a_link_or_an_id_that_opens_a_record_is_replaced(mt_tenant):
    """AADE's page of a receipt, the parcel's label, an author's profiles, the
    gateway's checkout and a visitor's upload."""
    checkout = "7a1f0c9e-4c1d-4b7a-9d0e-1f2a3b4c5d6e"
    qr = "https://www1.aade.gr/mydata/qr/deadbeef"
    label = "https://boxnow.example/label/real.pdf"
    profile = "https://www.linkedin.com/in/real-author"
    with tenant_context(mt_tenant):
        order = OrderFactory(user=None, num_order_items=0)
        Order.objects.filter(pk=order.pk).update(agent_checkout=checkout)
        invoice = Invoice.objects.create(
            order=order,
            invoice_number="INV-2026-990001",
            mydata_mark=400000000009901,
            mydata_qr_url=qr,
            mydata_authentication_code="REALAUTHCODE",
        )
        shipment = BoxNowShipmentFactory(order=order, label_url=label)
        author = BlogAuthor.objects.create(
            user=UserAccountFactory(), same_as=[profile]
        )
        upload = ContactAttachment.objects.create(
            contact=Contact.objects.create(
                name="Real Sender", email="s@real.example", message="hello"
            ),
            original_name="real.pdf",
            size=1,
            claim_deadline=timezone.now(),
        )
        path = f"contact/2026/12/{upload.uuid}.pdf"
        ContactAttachment.objects.filter(pk=upload.pk).update(file=path)

    call_command("staging_anonymise")

    assert (
        _left(
            mt_tenant.schema_name,
            checkout,
            qr,
            label,
            profile,
            "REALAUTHCODE",
            str(upload.uuid),
        )
        == []
    )
    with tenant_context(mt_tenant):
        assert Order.objects.get(
            pk=order.pk
        ).agent_checkout == fakes.remap_uuid(checkout)
        # A receipt AADE registered still reads as one.
        assert Invoice.objects.get(pk=invoice.pk).has_mydata_mark()
        moved = BoxNowShipment.objects.get(pk=shipment.pk)
        assert moved.label_url.startswith("https://staging.invalid/")
        assert BlogAuthor.objects.get(pk=author.pk).same_as == []
        twin = fakes.remap_uuid(upload.uuid)
        kept = ContactAttachment.objects.get(pk=upload.pk)
        assert kept.uuid == twin
        assert kept.file.name == f"contact/2026/12/{twin}.pdf"
