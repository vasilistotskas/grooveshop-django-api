"""Staff's two moves on a gift card withdrawal in the admin, the card a
statement keeps blocked, the buyer's data, and a statement racing a spend."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from django.contrib import admin
from django.db import transaction
from django.test import Client
from django.urls import reverse
from djmoney.money import Money
from extra_settings.models import Setting

from giftcard.admin import GiftCardAdmin
from giftcard.enum import GiftCardStatus, GiftCardWithdrawalStatus
from giftcard.factories import GiftCardPurchaseFactory
from giftcard.models import GiftCard
from giftcard.services import GiftCardError, GiftCardService
from giftcard.withdrawals import GiftCardWithdrawalService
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
    assert content.count("50,00") + content.count("50.00") >= 3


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
