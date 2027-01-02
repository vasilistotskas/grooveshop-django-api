"""``repair_early_returns``: an order in the state the releases before #1482
left it in, returned at a report after which its parcel was still delivered.

What putting its sale back does, case by case, is
``tests/integration/order/test_kept_goods.py``.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from io import StringIO

import pytest
from django.core import mail
from django.core.management import CommandError, call_command
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext
from djmoney.money import Money

from core.utils.i18n import store_language
from emails.models import EmailLog
from emails.optout import address_hash
from emails.status import Status
from notification.models.notification import Notification
from order.communications.email_claim import SENT
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.payment_transaction import PaymentTransactionKind
from order.factories.item import OrderItemFactory
from order.lifecycle import kept_goods
from order.lifecycle.kept_goods import Document, KeptSale
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.invoice import MyDataStatus
from order.models.order import Order, status_update_reservation_key
from order.models.payment_transaction import PaymentTransaction
from order.payments.ledger_entries import LedgerEntries
from order.payments.offline_settlement import OfflineSettlementService
from order.signals import order_completed
from product.models import Product
from shipping.interfaces import get_provider
from shipping.management.commands import repair_early_returns
from shipping.querysets import DEMO_SEED_KEY
from shipping_boxnow.models import BoxNowParcelEvent, BoxNowShipment
from tenant.models import Tenant
from tests.integration.shipping.support import (
    AMOUNT,
    COMPLETED,
    DELIVERED,
    PAID,
    RETURNED,
    SHIPPED,
    UNPAID,
    B,
    Parcel,
    cash_collections,
    customer_heard_nothing,
    standing_of,
    to_refund,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import registered_receipt_of
from tests.utils.receipt_movement import emailed

pytestmark = pytest.mark.django_db

#: Two in the afternoon in Athens.
DELIVERED_AT = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _run(*args: str) -> list[str]:
    said = StringIO()
    call_command("repair_early_returns", "--all-tenants", *args, stdout=said)
    return said.getvalue().splitlines()


def _was_late_and_then_delivered(parcel: Parcel, late: str) -> None:
    for hours, event in ((-5, late), (0, "delivered")):
        BoxNowParcelEvent.objects.create(
            shipment=parcel.row,
            webhook_message_id=f"{parcel.number}-{event}",
            event_type=event,
            event_time=DELIVERED_AT.replace(hour=DELIVERED_AT.hour + hours),
            raw_payload={},
        )
    BoxNowShipment.objects.filter(pk=parcel.row.pk).update(
        parcel_state="delivered", last_event_at=DELIVERED_AT
    )


@pytest.fixture
def returned_early(parcel_of):
    def make(*, cash: bool = True, late: str = "expired", **kwargs) -> Parcel:
        parcel = parcel_of(
            "boxnow",
            RETURNED,
            cash=cash,
            payment=UNPAID if cash else PAID,
            **{"follows": None, **kwargs},
        )
        _was_late_and_then_delivered(parcel, late)
        return parcel

    return make


def _booked(order: Order, parcel: Parcel) -> None:
    """The cash of *parcel*, on the ledger of *order*."""
    cash = get_provider(parcel.code).collected_cash(parcel.row)
    OfflineSettlementService.settle_cod_payment(
        order,
        amount=cash.amount,
        provider=cash.provider,
        reference=cash.reference,
    )


def _paid_back(parcel: Parcel, amount: Money) -> None:
    PaymentTransaction.objects.create(
        order=parcel.order,
        kind=PaymentTransactionKind.REFUND,
        provider="manual",
        provider_reference="r-1",
        amount=amount,
        charge=PaymentTransaction.objects.get(order=parcel.order),
    )


def _listed(parcel: Parcel, payment: str = "CANCELED") -> str:
    return (
        f"  order {parcel.order.pk}: RETURNED, payment {payment}, parcel "
        f"{parcel.number} (boxnow) delivered 2026-12-25 14:00"
    )


def _effects(*, cash: str = "put on the ledger", document: str) -> list[str]:
    return [
        f"      {line}"
        for line in (
            f"cash: 20.00 EUR, {cash}",
            "payment: COMPLETED, the store holds 20.00 EUR",
            (
                "order: DELIVERED, and COMPLETED if nothing of the payment went "
                "back"
            ),
            f"document: {document}",
            (
                "turnover: the sale counts from today; the month the order closed "
                "in stays as it is"
            ),
            "stock: as it is, no unit that the customer kept had gone back",
            "points: as for any completed order",
            (
                "customer: no email about the order; a request for a review as "
                "after any delivery, if the store sends them"
            ),
        )
    ]


NO_DOCUMENT = "none from the platform: the store issues the sale's itself"


def _tail(done: int, left: int, *, applied: bool) -> str:
    what = "set right" if applied else "to set right (dry run)"
    return f"{Tenant.objects.get().schema_name}: {done} order(s) {what}, {left} left alone."


def test_the_dry_run_says_all_it_does_and_changes_nothing(
    returned_early, staff_alerts
):
    parcel = returned_early()
    before = Order.objects.filter(pk=parcel.order.pk).values().get()
    history = OrderHistory.objects.count()

    said = _run()

    assert said[-10:] == [
        _listed(parcel),
        *_effects(document=NO_DOCUMENT),
        _tail(1, 0, applied=False),
    ]
    assert Order.objects.filter(pk=parcel.order.pk).values().get() == before
    assert cash_collections(parcel) == []
    assert OrderHistory.objects.count() == history
    assert staff_alerts() == []


@pytest.mark.parametrize("late", ["expired", "missing", "lost"])
def test_the_sale_is_put_back(
    returned_early, staff_alerts, django_capture_on_commit_callbacks, late
):
    parcel = returned_early(late=late)
    closed_at = Order.objects.get(pk=parcel.order.pk).closed_unpaid_at
    completed: list[int] = []

    def listener(sender, order, **kwargs):
        completed.append(order.pk)

    order_completed.connect(listener)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            said = _run("--apply")
    finally:
        order_completed.disconnect(listener)

    assert said[-10:] == [
        _listed(parcel),
        *_effects(document=NO_DOCUMENT),
        _tail(1, 0, applied=True),
    ]
    assert standing_of(parcel) == (COMPLETED, PAID)
    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
    order = Order.objects.get(pk=parcel.order.pk)
    # The month it closed in is not rewritten.
    assert order.closed_unpaid_at == closed_at
    assert order.sale_restored_at is not None
    assert to_refund() == []
    # Nobody is asked to refund it, and the customer hears nothing.
    assert staff_alerts() == []
    assert customer_heard_nothing()
    # What gives the points of a delivered and paid order.
    assert completed == [order.pk]
    assert OrderHistory.objects.filter(
        order=order, new_value__note__icontains=f"{parcel.number}"
    ).exists()
    assert _run("--apply")[-1] == _tail(0, 0, applied=True)


def test_after_the_cash_was_booked_as_owed_back(returned_early):
    parcel = returned_early()
    call_command(
        "book_collected_cash", "--all-tenants", "--apply", stdout=StringIO()
    )
    assert to_refund() == [parcel.order]

    said = _run("--apply")

    assert said[-10:-1] == [
        _listed(parcel),
        *_effects(cash="on the ledger already", document=NO_DOCUMENT),
    ]
    assert standing_of(parcel) == (COMPLETED, PAID)
    assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
    assert to_refund() == []


@pytest.fixture
def collected_after_it_expired(
    parcel_of, open_email_gates, django_capture_on_commit_callbacks
):
    """The whole way of an order with goods: sent, returned at ``expired`` (the
    customer reads it), collected and paid hours later."""

    @contextmanager
    def way(*, mydata: bool):
        parcel = parcel_of("boxnow", SHIPPED, follows=None)
        OrderItemFactory(order=parcel.order, price=Money(15, "EUR"), quantity=1)
        Order.objects.filter(pk=parcel.order.pk).update(
            shipping_price=Money(5, "EUR"),
            document_type=OrderDocumentTypeEnum.RECEIPT,
        )
        parcel.order.refresh_from_db()
        with mydata_enabled(ready=mydata), FakeAade():
            if mydata:
                registered_receipt_of(parcel.order)
            with django_capture_on_commit_callbacks(execute=True):
                OrderLifecycleService.update_order_status(
                    Order.objects.get(pk=parcel.order.pk), RETURNED
                )
            _was_late_and_then_delivered(parcel, "expired")
            mail.outbox.clear()
            Notification.objects.all().delete()
            yield parcel

    return way


@pytest.mark.usefixtures("no_weasyprint")
class TestTheWholeWayOfAnOrderWithGoods:
    @staticmethod
    def _told(parcel: Parcel) -> None:
        """Staff read that the customer believes it was returned."""
        told = EmailLog.objects.get(type_key="order.returned").sent_at
        with translation.override(store_language()):
            said = gettext(
                "On %(date)s the customer was told that the order was "
                "returned, and nobody has told them otherwise. You may want "
                "to write to them."
            ) % {
                "date": date_format(
                    timezone.localtime(told), "SHORT_DATE_FORMAT"
                )
            }
        assert OrderHistory.objects.filter(
            order=parcel.order, new_value__note__icontains=said
        ).exists()

    @staticmethod
    def _listed_as_told(lines: list[str]) -> bool:
        return (
            f"      tell them: on {timezone.localdate():%Y-%m-%d} the customer "
            "was told that the order was returned, and nobody has told them "
            "otherwise. The order's history says so to staff"
        ) in lines

    def test_with_mydata_on(
        self, collected_after_it_expired, django_capture_on_commit_callbacks
    ):
        with collected_after_it_expired(mydata=True) as parcel:
            first = Order.objects.get(pk=parcel.order.pk).invoice
            dry = _run()
            assert (
                "      document: a new receipt, issued and emailed to the "
                "customer"
            ) in dry
            assert self._listed_as_told(dry)
            assert Order.objects.get(pk=parcel.order.pk).invoice == first

            with django_capture_on_commit_callbacks(execute=True):
                _run("--apply")

            order = Order.objects.get(pk=parcel.order.pk)
            assert order.invoice != first
            assert (
                order.invoice.total,
                order.invoice.mydata_status,
            ) == (AMOUNT, MyDataStatus.CONFIRMED)
        assert standing_of(parcel) == (COMPLETED, PAID)
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        # Its receipt, and nothing else.
        [message] = mail.outbox
        assert message.to == [order.email]
        assert emailed(mail.outbox, order.invoice)
        self._told(parcel)

    def test_with_mydata_off(
        self, collected_after_it_expired, django_capture_on_commit_callbacks
    ):
        with collected_after_it_expired(mydata=False) as parcel:
            dry = _run()
            assert f"      document: {NO_DOCUMENT}" in dry
            assert self._listed_as_told(dry)

            with django_capture_on_commit_callbacks(execute=True):
                _run("--apply")

            order = Order.objects.get(pk=parcel.order.pk)
            assert order.invoice is None
        assert standing_of(parcel) == (COMPLETED, PAID)
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert customer_heard_nothing()
        self._told(parcel)
        with translation.override(store_language()):
            assert OrderHistory.objects.filter(
                order=order,
                new_value__note__icontains=str(kept_goods.left_to_do(order)),
            ).exists()

    @pytest.mark.parametrize(
        "what",
        [
            {"status": Status.BOUNCED},
            {"status": Status.FAILED},
            {"status": Status.SKIPPED_NO_RECIPIENT, "sent_at": None},
            {"status": Status.SKIPPED_SUPPRESSED, "sent_at": None},
            {"type_key": "order.shipped"},
            {"recipient_hash": address_hash("other@example.com")},
        ],
        ids=[
            "bounced",
            "failed",
            "no address",
            "suppressed",
            "another email",
            "another customer",
        ],
    )
    def test_not_of_a_customer_who_was_not_told(
        self, collected_after_it_expired, what
    ):
        """The order's mark is the same in all of them: it says no more than
        that nothing is left to send."""
        with collected_after_it_expired(mydata=False) as parcel:
            assert SENT is Order.objects.get(pk=parcel.order.pk).metadata.get(
                status_update_reservation_key(parcel.order.pk, RETURNED)
            )
            EmailLog.objects.filter(type_key="order.returned").update(**what)
            said = _run("--apply")

        assert not [line for line in said if "tell them" in line]
        with translation.override(store_language()):
            assert not OrderHistory.objects.filter(
                order=parcel.order,
                new_value__note__icontains=gettext(
                    "On %(date)s the customer was told that the order was "
                    "returned, and nobody has told them otherwise. You may "
                    "want to write to them."
                ).split("%(date)s")[1],
            ).exists()

    def test_the_first_email_of_this_order_gives_the_day(
        self, collected_after_it_expired
    ):
        """As for one told before the repair's release: delivered, and sent
        again days later. An order whose number starts with this one's is
        another's."""
        with collected_after_it_expired(mydata=False) as parcel:
            log = EmailLog.objects.get(type_key="order.returned")
            subject = log.subject
            days = {
                subject: 3,
                subject.replace(
                    f"#{parcel.order.pk}", f"#{parcel.order.pk}7"
                ): 9,
            }
            for text, ago in days.items():
                EmailLog.objects.create(
                    type_key=log.type_key,
                    recipient_hash=log.recipient_hash,
                    status=Status.DELIVERED,
                    subject=text,
                    sent_at=timezone.now() - timedelta(days=ago),
                )
            [told] = [line for line in _run() if "tell them" in line]

        first = timezone.localdate(timezone.now() - timedelta(days=3))
        assert told.strip().startswith(f"tell them: on {first:%Y-%m-%d} the")


@pytest.mark.parametrize(
    ("document", "said"),
    [
        (Document.NEW, "a new receipt, issued and emailed to the customer"),
        (
            Document.NEW_BY_HAND,
            "a new receipt, for the store to issue on the order's page",
        ),
        (Document.FIRST, "the first receipt stands"),
        (Document.BY_THE_STORE, NO_DOCUMENT),
    ],
)
def test_what_the_sale_and_the_customer_have(
    returned_early, monkeypatch, document, said
):
    returned_early()
    monkeypatch.setattr(
        kept_goods,
        "describe",
        lambda order: KeptSale(
            held=AMOUNT,
            gift_card_returned=Money("5.00", "EUR"),
            points_returned=100,
            units_back=0,
            unclear=(),
            document=document,
        ),
    )

    lines = _run()

    assert f"      document: {said}" in lines
    assert (
        "      stays with the customer: 5.00 EUR on a gift card, 100 point(s)"
    ) in lines


class TestLeftAlone:
    @pytest.mark.parametrize("args", [(), ("--apply",)])
    def test_one_that_follows_another_parcel(self, returned_early, args):
        parcel = returned_early(follows=B)

        said = _run(*args)

        assert said[-2:] == [
            f"{_listed(parcel)}; left alone: it follows another parcel, {B[0]}",
            _tail(0, 1, applied=bool(args)),
        ]
        assert standing_of(parcel) == (RETURNED, UNPAID)
        # Its cash is for ``book_collected_cash``, which tells staff of it.
        assert cash_collections(parcel) == []

    def test_one_whose_cash_is_of_another_order(self, returned_early):
        parcel, other = returned_early(), returned_early(follows=B)
        _booked(other.order, parcel)

        assert (
            f"{_listed(parcel)}; left alone: the ledger has this cash for "
            f"order {other.order.pk}"
        ) in _run("--apply")
        assert standing_of(parcel) == (RETURNED, UNPAID)

    @pytest.mark.parametrize("args", [(), ("--apply",)])
    def test_one_the_step_refuses(self, returned_early, args):
        """All of its cash was paid back."""
        parcel = returned_early()
        _booked(parcel.order, parcel)
        _paid_back(parcel, AMOUNT)
        why = kept_goods.refusal(Order.objects.get(pk=parcel.order.pk))
        assert why is not None

        assert _run(*args)[-2:] == [
            f"{_listed(parcel)}; left alone: {why}",
            _tail(0, 1, applied=bool(args)),
        ]
        assert standing_of(parcel) == (RETURNED, UNPAID)

    @pytest.mark.parametrize("args", [(), ("--apply",)])
    @pytest.mark.parametrize("went_back", ["nothing", "an amount"])
    def test_one_whose_goods_staff_put_back(
        self, returned_early, args, went_back
    ):
        """The courier's record proves the delivery, not that the goods
        stayed: they may have been brought back, and the cash handed over."""
        parcel = returned_early()
        item = OrderItemFactory(
            order=parcel.order, price=Money(15, "EUR"), quantity=2
        )
        item.refund(2, performed_by=None)
        if went_back == "an amount":
            _booked(parcel.order, parcel)
            _paid_back(parcel, Money(5, "EUR"))
        order = Order.objects.get(pk=parcel.order.pk)
        stock = Product.objects.get(pk=item.product_id).stock

        [line, tail] = _run(*args)[-2:]

        first = (
            "its page offers neither yet: book the cash first with "
            "“book_collected_cash --apply”. Then, "
            if went_back == "nothing"
            else ""
        )
        assert line == (
            f"{_listed(parcel, order.payment_status)}; left alone: staff put "
            f"units back into stock (2 of “{item.product_name}”) that no "
            "refund names, so the goods may have come back after the "
            f"delivery. {first}if the customer kept them, press “The customer "
            "kept the goods” on the order's page; if not, refund the cash "
            "there"
        )
        # What the page offers is what the line says.
        if first:
            assert not kept_goods.is_offered(order)
            call_command(
                "book_collected_cash",
                "--all-tenants",
                "--apply",
                stdout=StringIO(),
            )
        assert kept_goods.is_offered(Order.objects.get(pk=order.pk))
        assert first not in _run()[-2] or not first
        assert tail == _tail(0, 1, applied=bool(args))
        item.refresh_from_db()
        assert item.refunded_quantity == 2
        assert Product.objects.get(pk=item.product_id).stock == stock
        after = Order.objects.get(pk=order.pk)
        assert (after.status, after.sale_restored_at) == (RETURNED, None)

    @pytest.mark.parametrize("restocked", [False, True])
    @pytest.mark.parametrize("given_back", [None, "5.00", "20.00"])
    def test_one_paid_online(self, returned_early, restocked, given_back):
        """It never closed unpaid, so nothing of its sale was taken back. It is
        there at every run, with what staff did since and what to do."""
        parcel = returned_early(cash=False, late="missing")
        LedgerEntries.record_charge(
            parcel.order, amount=AMOUNT, provider="stripe", reference="pi_1"
        )
        item = OrderItemFactory(
            order=parcel.order, price=Money(15, "EUR"), quantity=2
        )
        if restocked:
            item.refund(2, performed_by=None)
        if given_back:
            _paid_back(parcel, Money(given_back, "EUR"))
        payment = Order.objects.get(pk=parcel.order.pk).payment_status
        if not restocked and not given_back:
            said = (
                "it was paid before it was returned, and nothing went back "
                "since: its payment, receipt, stock and turnover stand as "
                "they should. Only its status is wrong, and nothing changes "
                "that: do not refund it for it, and give the points it would "
                "have earned by hand"
            )
        else:
            units = (
                f"staff put units back into stock (2 of “{item.product_name}”)"
                if restocked
                else "no unit is back in stock"
            )
            money = f"{given_back} EUR" if given_back else "no money"
            said = (
                "it was paid before it was returned, and its parcel was "
                f"delivered. Since then {units} and {money} went back to the "
                "customer. Find out from the customer whether they have the "
                "goods. "
            ) + (
                "If they do, they have the payment as well: ask for the goods "
                "or the payment"
                if given_back == "20.00"
                else "Refund or restock the rest on the order's page, or leave "
                "it"
            )

        for _again in range(2):
            assert _run("--apply")[-2] == (
                f"{_listed(parcel, payment)}; left alone: {said}"
            )

        assert standing_of(parcel) == (RETURNED, payment)
        assert cash_collections(parcel) == []


@pytest.mark.parametrize("given_back", [None, "20.00"])
def test_one_paid_by_card_whose_parcel_was_for_cash(returned_early, given_back):
    """It is judged by what was paid before the cash, and the cash is named."""
    parcel = returned_early(late="missing")
    LedgerEntries.record_charge(
        parcel.order, amount=AMOUNT, provider="stripe", reference="pi_1"
    )
    Order.objects.filter(pk=parcel.order.pk).update(
        payment_status="COMPLETED", closed_unpaid_at=None
    )
    if given_back:
        _paid_back(parcel, Money(given_back, "EUR"))

    said = _run("--apply")[-2]

    assert (
        "the courier's cash is what they paid for them: once it is booked, press "
        "“The customer kept the goods” on the order's page" in said
        if given_back
        else "do not refund it for it" in said
    )
    assert said.endswith(
        ". The courier's cash is a second payment, which this run does not "
        "book: “book_collected_cash --apply” does, with its alert"
    )
    assert cash_collections(parcel) == []


def test_not_the_demo_stores_invented_ones(returned_early):
    parcel = returned_early()
    BoxNowShipment.objects.filter(pk=parcel.row.pk).update(
        metadata={DEMO_SEED_KEY: True}
    )

    assert _run()[-1] == _tail(0, 0, applied=False)


def test_a_return_after_a_delivery_is_no_early_one(returned_early):
    parcel = returned_early()
    OrderHistory.log_status_change(
        order=parcel.order, previous_status=SHIPPED, new_status=DELIVERED
    )

    assert _run()[-1] == _tail(0, 0, applied=False)


def test_nor_is_one_whose_parcel_is_still_late(parcel_of):
    parcel_of("boxnow", RETURNED, payment=UNPAID, follows=None).reports(
        "missing"
    )

    assert _run()[-1] == _tail(0, 0, applied=False)


def test_one_that_fails_keeps_no_other(returned_early, monkeypatch):
    fails, works = returned_early(), returned_early()
    step = kept_goods.customer_kept_the_goods

    def breaks_on_the_first(order, **kwargs):
        if order.pk == fails.order.pk:
            raise ValueError("no")
        return step(order, **kwargs)

    monkeypatch.setattr(
        kept_goods, "customer_kept_the_goods", breaks_on_the_first
    )

    with pytest.raises(
        CommandError, match=rf"NOT set right: \w+/order {fails.order.pk}: no"
    ):
        call_command(
            "repair_early_returns",
            "--all-tenants",
            "--apply",
            stdout=StringIO(),
            stderr=StringIO(),
        )

    assert standing_of(fails) == (RETURNED, UNPAID)
    # Its booking went with it, so ``book_collected_cash`` still finds it.
    assert cash_collections(fails) == []
    assert standing_of(works) == (COMPLETED, PAID)


def test_what_changed_before_the_lock_is_left_out(returned_early, monkeypatch):
    parcel = returned_early()
    locks = repair_early_returns.lock_order_and_shipments

    def changed_meanwhile(order_id):
        locks(order_id)
        Order.objects.filter(pk=order_id).update(status=COMPLETED)

    monkeypatch.setattr(
        repair_early_returns, "lock_order_and_shipments", changed_meanwhile
    )

    assert _run("--apply")[-1] == _tail(0, 0, applied=True)
    assert cash_collections(parcel) == []
