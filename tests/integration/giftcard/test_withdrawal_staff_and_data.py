"""Staff's two moves on a gift card withdrawal in the admin, the card a
statement keeps blocked, the buyer's data, and a statement racing a spend."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib import admin
from django.core import mail
from django.db import transaction
from django.test import Client
from django.urls import reverse
from djmoney.money import Money
from extra_settings.models import Setting
from rest_framework.test import APIClient

from giftcard.admin import GiftCardAdmin
from giftcard.enum import (
    GiftCardStatus,
    GiftCardTransactionKind,
    GiftCardWithdrawalStatus,
)
from giftcard.factories import GiftCardPurchaseFactory
from giftcard.models import (
    GiftCard,
    GiftCardPurchase,
    GiftCardTransaction,
    GiftCardWithdrawal,
)
from giftcard.services import GiftCardError, GiftCardService
from giftcard.withdrawals import GiftCardWithdrawalService
from order.factories.order import OrderFactory
from order.throttles import OrderLookupThrottle
from tests.utils.concurrency import in_thread
from user.factories.account import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user, compile_user_data


def _switch_on():
    Setting.objects.update_or_create(
        name="GIFT_CARDS_ENABLED",
        defaults={"value_type": Setting.TYPE_BOOL, "value_bool": True},
    )


def _statement(*, buyer=None):
    purchase = GiftCardPurchaseFactory(
        amount=Money(Decimal(50), "EUR"),
        buyer=buyer,
        buyer_email="buyer@example.com",
    )
    card = GiftCardService.complete_purchase(purchase)
    statement = GiftCardWithdrawalService.submit(
        purchase, key=uuid4(), full_name="Maria Buyer", reason="Not wanted"
    )
    return statement, card


def _staff_client() -> Client:
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


def _url(statement, name: str) -> str:
    return reverse(
        f"admin:giftcard_giftcardwithdrawal_{name}", args=[statement.pk]
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("action", "data", "status", "card_status"),
    [
        (
            "reject_withdrawal",
            {"note": "Agreed with the buyer"},
            GiftCardWithdrawalStatus.REJECTED,
            GiftCardStatus.ACTIVE,
        ),
        (
            "mark_withdrawal_refunded",
            {},
            GiftCardWithdrawalStatus.REFUNDED,
            GiftCardStatus.DISABLED,
        ),
    ],
)
def test_staff_close_a_statement_from_its_page(
    action, data, status, card_status
):
    statement, card = _statement()

    response = _staff_client().post(
        _url(statement, action), {"_form_submitted": "true", **data}
    )

    statement.refresh_from_db()
    card.refresh_from_db()
    assert response["HX-Redirect"] == _url(statement, "change")
    assert (statement.status, card.status) == (status, card_status)


@pytest.mark.django_db
def test_the_statement_page_opens():
    statement, _card = _statement()

    page = _staff_client().get(_url(statement, "change"))

    content = page.content.decode()
    assert page.status_code == 200
    assert "Maria Buyer" in content
    # The price and what is still to refund.
    assert content.count("50,00") + content.count("50.00") >= 2


@pytest.mark.django_db
def test_a_blocked_card_cannot_be_enabled_again_on_its_page():
    statement, card = _statement()
    readonly = GiftCardAdmin.get_readonly_fields

    card_admin = GiftCardAdmin(GiftCard, admin.site)

    fields = readonly(card_admin, None, card)
    GiftCardWithdrawalService.reject(statement, "")
    after = readonly(card_admin, None, card)

    assert ("status" in fields, "status" in after) == (True, False)


@pytest.mark.django_db
def test_the_buyers_statement_is_exported_and_erased():
    buyer = UserAccountFactory()
    statement, _card = _statement(buyer=buyer)

    [exported] = compile_user_data(buyer)["gift_card_withdrawals"]
    anonymise_and_delete_user(buyer)

    statement.refresh_from_db()
    assert (exported["full_name"], exported["reason"]) == (
        "Maria Buyer",
        "Not wanted",
    )
    assert "Maria" not in statement.full_name
    assert statement.email != "buyer@example.com"
    assert statement.reason == ""
    assert statement.personal_data_erased_at is not None
    assert GiftCardWithdrawalService.owed(statement.purchase) == Decimal(50)


@pytest.mark.django_db(transaction=True)
def test_an_order_that_waits_for_a_statement_cannot_spend_the_card():
    purchase = GiftCardPurchaseFactory(amount=Money(Decimal(50), "EUR"))
    card = GiftCardService.complete_purchase(purchase)
    _switch_on()

    def spend():
        with transaction.atomic():
            GiftCardService.plan_redemption(
                [card.code], Money(Decimal(10), "EUR"), without=(), lock=True
            )

    failures: list[BaseException] = []
    with transaction.atomic():
        GiftCardWithdrawalService.submit(
            purchase, key=uuid4(), full_name="Maria Buyer"
        )
        order = in_thread(spend, failures)
        waited = order.blocked_within(20)
    order.finish(30)

    assert waited is True
    assert [type(f) for f in failures] == [GiftCardError]
    assert failures[0].reason == "gift_card_not_redeemable"


@pytest.mark.django_db(transaction=True)
def test_a_statement_that_waits_for_an_order_counts_what_it_spent():
    purchase = GiftCardPurchaseFactory(amount=Money(Decimal(50), "EUR"))
    card = GiftCardService.complete_purchase(purchase)
    _switch_on()

    def withdraw():
        GiftCardWithdrawalService.submit(
            purchase, key=uuid4(), full_name="Maria Buyer"
        )

    failures: list[BaseException] = []
    with transaction.atomic():
        GiftCardService.plan_redemption(
            [card.code], Money(Decimal(10), "EUR"), without=(), lock=True
        )
        GiftCardTransaction.objects.create(
            gift_card=card,
            kind=GiftCardTransactionKind.REDEEM,
            amount=Decimal(-10),
        )
        statement = in_thread(withdraw, failures)
        waited = statement.blocked_within(20)
    statement.finish(30)

    assert (waited, failures) == (True, [])
    assert GiftCardWithdrawal.objects.get().owed_at_submit == Decimal(40)


@pytest.mark.django_db(transaction=True)
def test_a_statement_that_waits_for_a_refund_notice_counts_it():
    """The provider's notice holds the purchase's row, not yet the card's."""
    purchase = GiftCardPurchaseFactory(amount=Money(Decimal(50), "EUR"))
    GiftCardService.complete_purchase(purchase)
    _switch_on()

    def withdraw():
        GiftCardWithdrawalService.submit(
            purchase, key=uuid4(), full_name="Maria Buyer"
        )

    failures: list[BaseException] = []
    with transaction.atomic():
        GiftCardPurchase.objects.select_for_update().filter(
            pk=purchase.pk
        ).update(refunded_amount=Decimal(10))
        statement = in_thread(withdraw, failures)
        waited = statement.blocked_within(20)
    statement.finish(30)

    assert (waited, failures) == (True, [])
    assert GiftCardWithdrawal.objects.get().owed_at_submit == Decimal(40)


def _purchase(*, buyer=None):
    purchase = GiftCardPurchaseFactory(
        amount=Money(Decimal(50), "EUR"),
        buyer=buyer,
        buyer_email="buyer@example.com",
    )
    return purchase, GiftCardService.complete_purchase(purchase)


def _post(name: str, body: dict, *, user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client.post(reverse(name), body, format="json")


def _statement_body(purchase, **extra):
    return {
        "purchaseId": purchase.pk,
        "key": str(uuid4()),
        "fullName": "Maria Buyer",
        **extra,
    }


@pytest.mark.django_db
def test_a_staff_account_is_never_the_buyer():
    staff = UserAccountFactory(admin=True)
    purchase, _card = _purchase(buyer=staff)

    response = _post(
        "giftcard:giftcard-withdrawal", _statement_body(purchase), user=staff
    )

    assert response.status_code == 404
    assert not GiftCardWithdrawal.objects.exists()


@pytest.mark.django_db
def test_a_key_of_another_purchase_opens_nothing():
    first, _card = _purchase()
    second, _other = _purchase()
    body = _statement_body(first, email="buyer@example.com")
    _post("giftcard:giftcard-withdrawal", body)

    response = _post(
        "giftcard:giftcard-withdrawal", {**body, "purchaseId": second.pk}
    )

    assert response.status_code == 404
    assert list(
        GiftCardWithdrawal.objects.values_list("purchase_id", flat=True)
    ) == [first.pk]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name",
    ["giftcard:giftcard-withdrawal-lookup", "giftcard:giftcard-withdrawal"],
)
def test_both_posts_draw_on_the_order_lookups_budget(name):
    purchase, _card = _purchase()

    with (
        patch.object(OrderLookupThrottle, "allow_request", return_value=False),
        patch.object(OrderLookupThrottle, "wait", return_value=None),
    ):
        response = _post(
            name, _statement_body(purchase, email="buyer@example.com")
        )

    assert response.status_code == 429


@pytest.mark.django_db
def test_rejecting_sends_the_card_the_block_kept(
    django_capture_on_commit_callbacks,
):
    _switch_on()
    statement, card = _statement()
    GiftCard.objects.filter(pk=card.pk).update(delivered_at=None)
    mail.outbox.clear()

    with django_capture_on_commit_callbacks(execute=True):
        GiftCardWithdrawalService.reject(statement, "")

    assert [message.to for message in mail.outbox] == [[card.recipient_email]]


@pytest.mark.django_db
def test_an_erased_statement_is_rejected_without_a_note():
    buyer = UserAccountFactory()
    statement, _card = _statement(buyer=buyer)
    anonymise_and_delete_user(buyer)

    _staff_client().post(
        _url(statement, "reject_withdrawal"), {"_form_submitted": "true"}
    )

    statement.refresh_from_db()
    assert statement.status == GiftCardWithdrawalStatus.REJECTED


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("returned_and_refunded", "unrecovered"),
    [(True, 0), (False, 30)],
    ids=["everything settled", "dispute after the rest was refunded"],
)
def test_what_a_withdrawal_emptied_is_not_unrecovered(
    returned_and_refunded, unrecovered
):
    purchase, card = _purchase()
    _switch_on()
    order = OrderFactory(num_order_items=0)
    GiftCardTransaction.objects.create(
        gift_card=card,
        kind=GiftCardTransactionKind.REDEEM,
        amount=Decimal(-30),
        order=order,
    )
    GiftCardWithdrawalService.submit(
        purchase, key=uuid4(), full_name="Maria Buyer"
    )
    purchase.refresh_from_db()
    GiftCardService.record_provider_refunds(purchase, Decimal(20))
    if returned_and_refunded:
        GiftCardService.credit_refund(order)
        purchase.refresh_from_db()
        GiftCardService.record_provider_refunds(purchase, Decimal(50))
    else:
        purchase.refresh_from_db()
        GiftCardService.handle_purchase_reversal(purchase)

    purchase.refresh_from_db()
    assert purchase.unrecovered_amount == Decimal(unrecovered)
