"""Right-to-erasure must actually erase, and must be possible at all.

`POST /api/v1/user/account/<pk>/delete_account` revokes the caller's
tokens synchronously, broadcasts a force-logout, and answers
"Your account is being deleted."  Everything after that happens in
`delete_user_account_task`.  Two ways that promise was broken:

1. `BlogAuthor.user` is the one `PROTECT` foreign key to `UserAccount`,
   so `user.delete()` raised `ProtectedError` for anyone who had ever
   authored a post.  The function is atomic, so the rollback left the
   account completely intact — while the person had already been logged
   out and told they were erased.  The task retries twice and gives up.

2. Every other non-cascading FK is `SET_NULL`, which severs the link and
   leaves every denormalised copy of the subject's data sitting on the
   row: search queries with their IP, user agent and session key;
   redemption and gift-card email addresses; the request metadata on
   order-history rows.
"""

from __future__ import annotations

import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone
from djmoney.money import Money
from simple_history.utils import get_history_model_for_model

from blog.factories.author import BlogAuthorFactory
from blog.factories.post import BlogPostFactory
from blog.models.post import BlogPost
from cart.factories.cart import CartFactory
from cart.models import CartAttribution
from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCard
from meta_capi.models import MetaCapiEventLog
from order.communications.send_again import (
    choice_of,
    emails_due,
    send_again,
)
from order.enum.attribution import OrderSourceType
from order.enum.status import OrderStatus
from order.factories import (
    OrderAttributionFactory,
    OrderFactory,
    PaymentTransactionFactory,
)
from order.inventory.stock import StockManager
from order.lifecycle.cancel import OrderCancellation
from order.models import OrderItem
from order.models.attribution import OrderAttribution
from order.models.history import OrderHistory
from order.models.order import Order
from order.tasks.shipping_email import send_shipping_notification_email
from order.withdrawals.service import WithdrawalService
from pay_way.factories import PayWayFactory
from product.enum.review import ReviewStatus
from product.factories import ProductFactory
from product.factories.review import ProductReviewFactory
from product.models.review_answer import ReviewAnswer
from product.review_answers import answer_review
from promotion.factories.promotion import PromotionFactory
from promotion.models.redemption import PromotionRedemption
from search.models import SearchQuery
from shipping.models import ShippingProvider
from shipping_acs.factories import (
    AcsShipmentFactory,
    AcsTrackingEventFactory,
)
from shipping_acs.models import (
    AcsApiCall,
    AcsCodPayout,
    AcsShipment,
)
from shipping_acs.services.common import audit_envelope, delivery_notes
from shipping_boxnow.factories import (
    BoxNowParcelEventFactory,
    BoxNowShipmentFactory,
)
from tests.utils.orders import courier_cash_order
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.withdrawals import withdrawal_order
from user.factories.account import UserAccountFactory
from user.models.data_export import UserDataExport
from user.services.gdpr import anonymise_and_delete_user, compile_user_data
from user.tasks import delete_user_account_task

User = get_user_model()


def test_an_account_that_authored_a_post_can_be_erased(subject):
    author = BlogAuthorFactory(user=subject)
    post = BlogPostFactory(author=author)

    counts = anonymise_and_delete_user(subject)

    assert counts["blog_authors"] >= 1
    assert not User.objects.filter(pk=subject.pk).exists()

    # The article is the store's content and stays published; only the
    # authorship identity goes.
    post.refresh_from_db()
    assert BlogPost.objects.filter(pk=post.pk).exists()
    assert post.author_id is None


def test_search_history_does_not_survive_the_account(subject):
    SearchQuery.objects.create(
        user=subject,
        query="something they would not want kept",
        ip_address="203.0.113.7",
        user_agent="Mozilla/5.0",
        session_key="sess-abc",
        results_count=3,
        estimated_total_hits=3,
    )

    anonymise_and_delete_user(subject)

    assert not SearchQuery.objects.filter(
        query="something they would not want kept"
    ).exists()


def test_promotion_and_giftcard_addresses_are_scrubbed(subject):
    card = GiftCardFactory(
        issued_to=subject,
        recipient_email=subject.email,
        recipient_name="Real Person",
    )

    anonymise_and_delete_user(subject)

    card.refresh_from_db()
    assert card.recipient_email == ""
    assert subject.email not in card.recipient_name
    # The instrument itself survives — erasing a holder must not destroy
    # the stored value.
    assert GiftCard.objects.filter(pk=card.pk).exists()
    assert card.code


def test_order_history_keeps_the_row_but_not_the_network_identity(subject):
    order = OrderFactory(user=subject)
    entry = OrderHistory.objects.create(
        order=order,
        user=subject,
        ip_address="203.0.113.9",
        user_agent="Mozilla/5.0",
    )

    anonymise_and_delete_user(subject)

    entry.refresh_from_db()
    assert entry.ip_address is None
    assert entry.user_agent == ""


def test_the_cart_source_goes_with_the_cart_and_the_order_keeps_its_own(
    subject,
):
    """A cart's first-touch source is deleted with the cart the account
    owns. The order keeps its attribution row, checkout source and cart
    source alike, as the order itself is kept (tax law): erasure does not
    scrub either."""
    cart = CartFactory(user=subject, num_cart_items=0)
    CartAttribution.objects.create(
        cart=cart,
        source_type=OrderSourceType.SOCIAL,
        source="instagram",
        landing_path="/products/7",
    )
    kept = OrderAttributionFactory(
        order=OrderFactory(user=subject),
        source="google",
        landing_path="/products/7",
        cart_source_type=OrderSourceType.SOCIAL,
        cart_source="instagram",
    )

    anonymise_and_delete_user(subject)

    assert not CartAttribution.objects.exists()
    row = OrderAttribution.objects.get(pk=kept.pk)
    assert (row.source, row.landing_path) == ("google", "/products/7")
    assert row.cart_source == "instagram"


def test_a_failing_purge_is_not_reported_as_a_completed_erasure(
    subject, monkeypatch
):
    """The allauth block used to swallow its own DELETE failures.

    It sat three lines above a comment explaining why swallowing there
    is wrong — the two blocks below it had been fixed and this one had
    not — so a failure to remove the subject's email addresses still
    logged "GDPR deletion complete" and returned a tally.
    """

    class _Boom(Exception):
        pass

    def _explode(*args, **kwargs):
        raise _Boom("delete failed")

    # On the manager INSTANCE, not its class: EmailAddress, User and
    # every other model share the same Manager class, so patching
    # there would blow up the assertion below as well.
    monkeypatch.setattr(EmailAddress.objects, "filter", _explode)

    with pytest.raises(_Boom):
        anonymise_and_delete_user(subject)

    assert User.objects.filter(pk=subject.pk).exists()


def test_export_bundles_do_not_outlive_the_account(subject, tmp_path):
    """`UserDataExport.user` is CASCADE, so the rows go — the files did not.

    A right-of-access bundle is the single most complete copy of the
    subject's data the system produces. Deleting the account took the
    row that named it and left the JSON on the private-media volume with
    nothing pointing at it; the expiry sweep walks rows, so it would
    never see the file again.
    """
    bundle = tmp_path / "export.json"
    bundle.write_text('{"email": "subject@example.gr"}', encoding="utf-8")
    UserDataExport.objects.create(
        user=subject,
        status=UserDataExport.Status.READY,
        file_path=bundle.name,
        file_size=bundle.stat().st_size,
        expires_at=timezone.now() + timezone.timedelta(days=7),
    )

    with patch(
        "user.services.gdpr.get_export_location", return_value=str(tmp_path)
    ):
        counts = anonymise_and_delete_user(subject)

    assert counts["export_files_deleted"] == 1
    assert not bundle.exists()


def test_a_bundle_that_will_not_delete_aborts_the_whole_erasure(
    subject, tmp_path
):
    """No partial erasure: either the data is gone or nothing moved.

    Raising rather than logging means the task retries, and the retry is
    idempotent — a file already removed on the failed attempt is simply
    not there the next time.
    """
    bundle = tmp_path / "export.json"
    bundle.write_text("{}", encoding="utf-8")
    UserDataExport.objects.create(
        user=subject,
        status=UserDataExport.Status.READY,
        file_path=bundle.name,
        file_size=2,
        expires_at=timezone.now() + timezone.timedelta(days=7),
    )

    with (
        patch(
            "user.services.gdpr.get_export_location", return_value=str(tmp_path)
        ),
        patch("os.remove", side_effect=OSError("read-only volume")),
        pytest.raises(OSError),
    ):
        anonymise_and_delete_user(subject)

    assert User.objects.filter(pk=subject.pk).exists()
    assert bundle.exists()


# Column types the sweep reads, as ``information_schema`` names them.
_TEXT_TYPES = ("character varying", "text", "json", "jsonb")


def _tables_holding(needles: list[str]) -> dict[str, list[str]]:
    """Each needle found anywhere in the current schema, by
    ``table.column``: every text and JSON column of every table."""
    schema = connection.schema_name
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND data_type = ANY(%s)",
            [schema, list(_TEXT_TYPES)],
        )
        columns = cursor.fetchall()
        found: dict[str, list[str]] = {}
        patterns = [f"%{needle.casefold()}%" for needle in needles]
        for table, column in columns:
            cursor.execute(
                f'SELECT lower("{column}"::text) FROM "{schema}"."{table}" '
                f'WHERE lower("{column}"::text) LIKE ANY(%s)',
                [patterns],
            )
            for (text,) in cursor.fetchall():
                for needle in needles:
                    if needle.casefold() in text:
                        found.setdefault(needle, []).append(f"{table}.{column}")
    return found


class _Couriers:
    """Both carriers' HTTP clients: every cancel is accepted."""

    def __call__(self):
        return self

    def delete_voucher(self, *_args, **_kwargs):
        return None

    def cancel_parcel(self, *_args, **_kwargs):
        return None


def test_no_value_of_the_subject_survives_on_what_erasure_keeps(
    subject, monkeypatch, django_capture_on_commit_callbacks
):
    """Nothing of the subject's survives anywhere in the store's schema:
    every text and JSON column of every table is searched after the
    erasure, so a copy under any key or in any table fails this test.

    The data gets there the way the code puts it: two orders are
    canceled through ``OrderCancellation.cancel_order`` with a typed reason
    (one restocks a line and refunds its payment, both cancel their
    parcel), and the carriers' records carry what each carrier writes.
    A third order is soft-deleted, as an admin delete leaves it."""
    monkeypatch.setattr("shipping_acs.client.AcsClient", _Couriers())
    monkeypatch.setattr("shipping_boxnow.client.BoxNowClient", _Couriers())

    name = "Ζηνοβία Αρβανιτάκη"
    phone = "6912345678"
    note = f"Κουδούνι Αρβανιτάκη, {phone}"
    ip = "203.0.113.77"
    reason = "Μετακομίζω στη Λάρισα, στο σπίτι της Ζηνοβίας"
    personal = {
        "user": subject,
        "first_name": "Ζηνοβία",
        "last_name": "Αρβανιτάκη",
        "email": "zinovia.arvanitaki@example.gr",
        "phone": f"+30{phone}",
        "street": "Ζωοδόχου Πηγής",
        "street_number": "17Β",
        "address_line_2": "Διαμ. 3Α, 2ος όροφος",
        "city": "Χαλάνδρι",
        "zipcode": "15231",
        "customer_notes": note,
        # Billing of an order without an issued invoice: erased too.
        "billing_company_name": "Αρβανιτάκη Ζηνοβία Ατομική",
        "billing_vat_id": "998877665",
        "document_type": "RECEIPT",
        "status": "PROCESSING",
        "metadata": {
            "meta": {
                "client_ip_address": ip,
                "client_user_agent": "SubjectBrowser/1.0",
                "fbp": "fb.1.1700000000.subjectfbp",
                "fbc": "fb.1.1700000000.subjectfbc",
            },
            "ga4": {
                "client_id": "987654321.1700000000",
                "session_id": "1700000555",
                "ad_user_data": True,
                "ad_personalization": True,
            },
            "google_ads": {
                "gclid": "subjectgclid-click",
                "ad_user_data": True,
                "ad_personalization": True,
            },
            "promotions": [{"code": "WELCOME"}],
        },
    }

    # 1. Cash on delivery by ACS: a line restocked, the voucher deleted.
    by_acs = courier_cash_order(
        shipping_provider=ShippingProvider.objects.get(code="acs"),
        shipping_kind="home_delivery",
        payment_status="PENDING",
        **personal,
    )
    product = ProductFactory(stock=10)
    OrderItem.objects.create(
        order=by_acs,
        product=product,
        quantity=2,
        price=product.price,
        sort_order=1,
    )
    StockManager.decrement_stock(
        product_id=product.id, quantity=2, order_id=by_acs.id, reason="sold"
    )
    acs = AcsShipmentFactory(
        order=by_acs,
        with_voucher=True,
        voucher_no="7400000001",
        metadata={
            "billing_code": "BILLING",
            "multipart_vouchers": ["7400000002"],
            # A voucher a re-mint replaced: its polls still name the buyer.
            "previous_vouchers": ["7400000008"],
            "create_request": audit_envelope(
                {"Delivery_Notes": delivery_notes(by_acs).sent, "Weight": "1"},
                by_acs,
            ),
            "last_error": {
                "request_params": {
                    "Recipient_Name": name,
                    "Recipient_Phone": phone,
                },
            },
        },
    )
    # 2. Paid by card, to a BOX NOW locker: refunded, the parcel canceled.
    by_boxnow = OrderFactory(
        num_order_items=0,
        pay_way=PayWayFactory.create_online_payment(),
        shipping_provider=ShippingProvider.objects.get(code="boxnow"),
        shipping_kind="pickup_point",
        payment_status="COMPLETED",
        payment_id="pi_subject",
        **personal,
    )
    PaymentTransactionFactory(
        order=by_boxnow,
        amount=by_boxnow.total_price,
        provider_reference="pi_subject",
    )
    boxnow = BoxNowShipmentFactory(
        order=by_boxnow,
        with_parcel=True,
        metadata={
            "create_request": {"orderNumber": "1", "description": note},
            "last_error": {"response_text": f"bad phone {phone}"},
        },
    )
    # 3. Deleted by staff in the admin: soft, so its data is still there.
    hidden = OrderFactory(num_order_items=0, **personal)
    Order.objects.filter(pk=hidden.pk).delete()

    with (
        FakeStripeRefunds(),
        django_capture_on_commit_callbacks(execute=True),
    ):
        for order in (by_acs, by_boxnow):
            OrderCancellation.cancel_order(
                order,
                reason=reason,
                refund_payment=True,
                customer_initiated=False,
            )

    # What each carrier writes and sends back.
    AcsApiCall.objects.create(
        alias="ACS_Create_Voucher",
        duration_ms=1,
        outcome="ok",
        order_id=by_acs.id,
        request_params={"Recipient_Name": name, "Delivery_Notes": note},
    )
    AcsApiCall.objects.create(
        alias="ACS_Trackingsummary",
        duration_ms=1,
        outcome="ok",
        voucher_no="7400000002",
        response={"recipient": name},
    )
    # A COD answer lists many parcels and names no order or voucher.
    cod_answer = AcsApiCall.objects.create(
        alias="ACS_COD_Beneficiary_Info",
        duration_ms=1,
        outcome="ok",
        response={
            "Table_Data": [
                {"POD": "7400000001", "Parcel_Receiver": name},
                {"POD": "7499999998", "Parcel_Receiver": "ΑΛΛΟΣ ΠΕΛΑΤΗΣ"},
            ]
        },
    )
    AcsApiCall.objects.create(
        alias="ACS_Trackingsummary",
        duration_ms=1,
        outcome="ok",
        voucher_no="7400000008",
        response={"recipient": name},
    )
    other_call = AcsApiCall.objects.create(
        alias="ACS_Trackingsummary",
        duration_ms=1,
        outcome="ok",
        voucher_no="7499999999",
    )
    # What staff wrote about the money.
    AcsShipment.objects.filter(pk=acs.pk).update(
        cod_received_outside_acs_note=f"Τράπεζα, από {name}"
    )
    AcsTrackingEventFactory(
        shipment=acs,
        notes=f"Παρέλαβε η {name}",
        raw_payload={
            "checkpoint_action": "ΠΑΡΑΔΟΣΗ",
            "checkpoint_notes": f"Παρέλαβε η {name}",
        },
    )
    payout = AcsCodPayout.objects.create(
        voucher_no="7400000001",
        shipment=acs,
        pod="7400000001",
        parcel_receiver=name,
        raw_payload={"POD": "7400000001", "Parcel_Receiver": name},
        reconciliation_note=f"Πλήρωσε η {name} στο κατάστημα",
    )
    # A webhook event as BOX NOW sends it: its data names the customer.
    BoxNowParcelEventFactory(
        shipment=boxnow,
        additional_information=f"Για {name}",
        raw_payload={
            "specversion": "1.0",
            "type": "gr.boxnow.parcel_event_change",
            "data": {
                "parcelId": "9000000001",
                "event": "delivered",
                "customer": {
                    "name": name,
                    "email": "zinovia.arvanitaki@example.gr",
                    "phoneNumber": f"+30{phone}",
                },
                "additionalInformation": f"Για {name}",
            },
        },
    )

    anonymise_and_delete_user(subject)

    leaks = _tables_holding(
        [
            "Ζηνοβία",
            "Αρβανιτάκη",
            "zinovia.arvanitaki",
            phone,
            "Ζωοδόχου",
            "Διαμ. 3Α",
            "15231",
            "Κάτω Χαλάνδρι",
            ip,
            "SubjectBrowser",
            "subjectfbp",
            "subjectfbc",
            "987654321.1700000000",
            "1700000555",
            "subjectgclid-click",
            reason,
            "998877665",
        ]
    )
    assert not leaks, {k: sorted(set(v)) for k, v in leaks.items()}

    # What is not the subject's stays.
    for order in (by_acs, by_boxnow):
        order.refresh_from_db()
        assert order.personal_data_erased_at is not None
        assert order.metadata["promotions"] == [{"code": "WELCOME"}]
    assert Order.objects.all_with_deleted().get(pk=hidden.pk).user_id is None
    acs.refresh_from_db()
    assert acs.metadata["billing_code"] == "BILLING"
    assert acs.metadata["create_request"] == {"Weight": "1"}
    payout.refresh_from_db()
    # ACS's POD is the voucher number it reported, not personal data.
    assert payout.pod == "7400000001"
    assert AcsApiCall.objects.filter(pk=other_call.pk).exists()
    assert not AcsApiCall.objects.filter(pk=cod_answer.pk).exists()


def test_the_billing_of_an_issued_invoice_stays(subject):
    """The counterparty of an invoice issued in timologio is kept with it
    (tax law); the rest of the order is erased."""
    order = OrderFactory(
        user=subject,
        billing_vat_id="998877665",
        billing_company_name="Εταιρεία ΑΕ",
        timologio_invoice_mark=400001234567890,
    )

    anonymise_and_delete_user(subject)

    order.refresh_from_db()
    assert order.billing_vat_id == "998877665"
    assert order.billing_company_name == "Εταιρεία ΑΕ"
    assert order.first_name == "[deleted]"


@pytest.mark.parametrize(
    ("document_type", "status", "kept"),
    [
        ("INVOICE", "DELIVERED", True),
        ("INVOICE", "PENDING", True),
        ("INVOICE", "CANCELED", False),
        ("RECEIPT", "DELIVERED", False),
    ],
)
def test_the_billing_of_an_owed_invoice_stays(
    subject, document_type, status, kept
):
    """An INVOICE order staff have yet to issue in timologio needs its
    counterparty; a canceled one or a receipt does not."""
    order = OrderFactory(
        user=subject,
        document_type=document_type,
        status=status,
        billing_vat_id="998877665",
        billing_company_name="Αρβανιτάκη Ατομική",
    )

    anonymise_and_delete_user(subject)

    order.refresh_from_db()
    assert (order.billing_vat_id == "998877665") is kept
    assert (order.billing_company_name == "Αρβανιτάκη Ατομική") is kept


def test_a_guest_order_with_a_verified_address_is_the_subjects(subject):
    """A guest order placed with an address the account verified is the
    subject's, as every other guest record is: erased (and exported). One
    placed with an address the account never proved is not."""
    EmailAddress.objects.create(
        user=subject, email=subject.email, verified=True, primary=True
    )
    guest = OrderFactory(user=None, email=subject.email.upper())
    stranger = OrderFactory(user=None, email="stranger@example.gr")
    # What a guest order writes with no user: found by its order.
    redemption = PromotionRedemption.objects.create(
        promotion=PromotionFactory(),
        order=guest,
        email=subject.email,
        amount=Money("5.00", "EUR"),
    )
    MetaCapiEventLog.objects.create(
        event_name="Purchase", event_id="guest-purchase", order=guest
    )

    anonymise_and_delete_user(subject)

    guest.refresh_from_db()
    stranger.refresh_from_db()
    redemption.refresh_from_db()
    assert redemption.email == ""
    assert not MetaCapiEventLog.objects.filter(order=guest).exists()
    assert guest.email.endswith("@deleted.invalid")
    assert guest.personal_data_erased_at is not None
    assert stranger.email == "stranger@example.gr"
    assert stranger.personal_data_erased_at is None


def test_a_guest_order_under_an_unverified_address_of_the_account_stays(
    subject,
):
    """An address the account holds but never verified may be anyone's:
    a guest order placed with it is neither erased nor exported."""
    EmailAddress.objects.create(
        user=subject, email=subject.email, verified=True, primary=True
    )
    EmailAddress.objects.create(
        user=subject, email="unproven@example.gr", verified=False
    )
    guest = OrderFactory(user=None, email="unproven@example.gr")

    assert guest.id not in {
        o["id"] for o in compile_user_data(subject)["orders"]
    }
    anonymise_and_delete_user(subject)

    guest.refresh_from_db()
    assert guest.email == "unproven@example.gr"
    assert guest.personal_data_erased_at is None


def test_a_namesake_keeps_their_acs_calls(subject):
    """ACS calls are found by the subject's own vouchers, never by a name
    or a phone: another customer with the same name keeps theirs."""
    order = OrderFactory(
        user=subject, first_name="Γιώργος", last_name="Παπαδόπουλος"
    )
    AcsShipmentFactory(order=order, voucher_no="7400000006")
    namesake = OrderFactory(
        user=UserAccountFactory(),
        first_name="Γιώργος",
        last_name="Παπαδόπουλος",
    )
    AcsShipmentFactory(order=namesake, voucher_no="7400000007")
    theirs = AcsApiCall.objects.create(
        alias="ACS_Trackingsummary",
        duration_ms=1,
        outcome="ok",
        voucher_no="7400000007",
        response={"recipient": "ΓΙΩΡΓΟΣ ΠΑΠΑΔΟΠΟΥΛΟΣ", "phone": "6912345678"},
    )
    # A voucher number inside a longer one is not that voucher.
    longer = AcsApiCall.objects.create(
        alias="ACS_COD_Beneficiary_Info",
        duration_ms=1,
        outcome="ok",
        response={"Table_Data": [{"POD": "74000000061"}]},
    )
    mine = AcsApiCall.objects.create(
        alias="ACS_COD_Beneficiary_Info",
        duration_ms=1,
        outcome="ok",
        response={"Table_Data": [{"POD": "7400000006"}]},
    )

    anonymise_and_delete_user(subject)

    assert AcsApiCall.objects.filter(pk__in=[theirs.pk, longer.pk]).count() == 2
    assert not AcsApiCall.objects.filter(pk=mine.pk).exists()


def test_an_order_whose_voucher_was_never_minted_is_erased(subject):
    """A shipment with no voucher yet (``voucher_no`` is ``None``) is part
    of the erasure like any other, and stops nothing."""
    order = OrderFactory(user=subject, first_name="Ζηνοβία")
    shipment = AcsShipmentFactory(
        order=order,
        voucher_no=None,
        metadata={"last_error": {"request_params": {"Recipient_Phone": "1"}}},
    )

    anonymise_and_delete_user(subject)

    order.refresh_from_db()
    shipment.refresh_from_db()
    assert order.first_name == "[deleted]"
    assert "last_error" not in shipment.metadata


def test_a_withdrawal_statement_keeps_nothing_of_the_subject(subject):
    """The statement's name, email and reason go, and so does every copy
    staff made of them in a rejection note: also the email the order had
    when the statement was sent, and a reason that holds the name."""
    order = withdrawal_order(
        1,
        user=subject,
        first_name="Alice",
        last_name="Example",
        email="alice.first@example.gr",
    )
    reason = "Alice Example requires treatment at Clinic Delta"
    statement = WithdrawalService.submit(
        order,
        key=uuid4(),
        full_name="Alice Example",
        lines=[(order.items.get().pk, 1)],
        reason=reason,
    )
    Order.objects.filter(pk=order.pk).update(email="alice.later@example.gr")
    WithdrawalService.reject(
        statement,
        f"{reason} (customer statement), sent from alice.first@example.gr",
    )

    anonymise_and_delete_user(subject)

    statement.refresh_from_db()
    kept = (
        statement.full_name,
        statement.email,
        statement.reason,
        statement.staff_note,
    )
    for value in ("Alice", "Clinic Delta", "alice.first", "alice.later"):
        assert not any(value in text for text in kept), value


def test_an_address_corrected_since_goes_from_the_orders_history(subject):
    """An email was sent to the address the order had, staff corrected it and
    sent it again: the history names both."""
    order = OrderFactory(
        user=subject,
        status=OrderStatus.SHIPPED,
        tracking_number="TRK-1",
        shipping_carrier="ELTA",
        email="alice.first@example.gr",
        num_order_items=0,
    )
    send_shipping_notification_email.apply(args=[order.pk])
    order.email = "alice.later@example.gr"
    order.save(update_fields=["email"])
    [shipped] = [
        each for each in emails_due(order) if each.type_key == "order.shipped"
    ]
    send_again(order.pk, choice_of(order, shipped), by="staff@example.com")

    def named() -> list[str]:
        history = json.dumps(
            list(
                OrderHistory.objects.filter(order=order).values_list(
                    "new_value", flat=True
                )
            )
        )
        return [
            address
            for address in ("alice.first", "alice.later")
            if address in history
        ]

    assert named() == ["alice.first", "alice.later"]

    anonymise_and_delete_user(subject)

    assert named() == []


@pytest.mark.parametrize(
    "note",
    [
        "Order confirmation email sent to {} — subject: Order Received - #1",
        "Status update email sent to {} for DELIVERED status — subject: x",
        "Shipping confirmation email sent to {} with tracking number 1 via ACS",
        "Refund confirmation email sent to {} (€10.00)",
        "Receipt INV-1 emailed to {}",
        "Credit receipt CRD-1 emailed to {}",
    ],
)
def test_an_older_note_of_an_email_loses_its_address_too(subject, note):
    """Its address is only in its text, and the order has another one now.
    A staff member's address in another note is not the customer's."""
    order = OrderFactory(
        user=subject, email="alice.later@example.gr", num_order_items=0
    )
    OrderHistory.log_note(order, note.format("alice.first@example.gr"))
    OrderHistory.log_note(order, "Confirmed by staff@example.com")

    anonymise_and_delete_user(subject)

    said = set(
        OrderHistory.objects.filter(order=order).values_list(
            "new_value__note", flat=True
        )
    )
    assert {
        note.format("[deleted]"),
        "Confirmed by staff@example.com",
    } <= said


@pytest.mark.django_db(transaction=True)
class TestTheTaskOutsideATransaction:
    """The worker runs the task with no transaction open, where a
    ``select_for_update`` without one raises. A test inside the usual test
    transaction passes without the erasure's own ``atomic``."""

    def _account_with_an_answered_review(self):
        user = UserAccountFactory(num_addresses=0)
        order = OrderFactory(user=user, email=user.email, num_order_items=0)
        review = ProductReviewFactory(
            user=user,
            product=ProductFactory(num_images=0, num_reviews=0),
            status=ReviewStatus.TRUE,
        )
        answer_review(None, review.pk, text="Thank you, Maria.", language="en")
        return user, order

    def test_it_erases_the_account(self):
        user, order = self._account_with_an_answered_review()
        assert not connection.in_atomic_block

        result = delete_user_account_task.run(user.pk)

        assert result["status"] == "success"
        assert not get_user_model().objects.filter(pk=user.pk).exists()
        assert not ReviewAnswer.objects.exists()
        assert not get_history_model_for_model(ReviewAnswer).objects.exists()
        order.refresh_from_db()
        assert order.user_id is None
        assert order.email.endswith("@deleted.invalid")

    def test_a_failure_halfway_erases_nothing(self):
        user, order = self._account_with_an_answered_review()

        with (
            patch.object(
                get_user_model(), "delete", side_effect=RuntimeError("halfway")
            ),
            pytest.raises(RuntimeError, match="halfway"),
        ):
            delete_user_account_task.run(user.pk)

        order.refresh_from_db()
        assert order.user_id == user.pk
        assert order.email == user.email
        assert ReviewAnswer.objects.count() == 1
