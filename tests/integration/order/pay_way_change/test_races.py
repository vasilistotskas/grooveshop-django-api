"""What happens between the provider's answer and the save (#1565): a payment
that lands, a page that is opened, a voucher that is asked for, the sweep of
unpaid orders and the customer's next checkout."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import psycopg
import pytest
from django.db import connection, transaction
from django.utils import timezone
from django_tenants.utils import schema_context

from order.checkout import supersede
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import (
    CartNotReadyError,
    OrderChangedDuringPaymentError,
    PayWayNotChangedError,
)
from order.lifecycle import pay_way_change
from order.models.order import Order
from order.payments import payment_hold
from order.payments.start import PaymentStartService
from order.payments.stripe_settlement import settle_checkout_session
from order.payments.viva_provider import VivaWalletPaymentProvider
from order.tasks.periodic import auto_cancel_stuck_pending_orders
from shipping.services import ShippingService
from shipping_acs.models import AcsShipment
from tests.integration.order.pay_way_change.support import (
    LINK,
    PENDING,
    an_order,
    cash,
    change,
    row,
    transfer,
    viva,
    with_link,
)
from tests.utils.concurrency import Worker, in_thread
from tests.utils.guest_checkout import GuestCheckout
from tests.utils.viva import FakeVivaApi
from tests.utils.voucher_states import add_shipment

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("vouchers")]

#: Seconds another connection has to finish.
WAIT = 20


@pytest.fixture
def then(monkeypatch):
    """Something happens once the old payment was ended, before the save."""

    def after_the_end(happens) -> None:
        end = supersede.end_payments

        def ended(*args, **kwargs):
            payments = end(*args, **kwargs)
            happens()
            return payments

        monkeypatch.setattr(supersede, "end_payments", ended)

    return after_the_end


def _refused(order: Order, pay_way) -> str:
    with (
        FakeVivaApi(payment_orders={LINK: PENDING}),
        pytest.raises(PayWayNotChangedError) as refused,
    ):
        change(order, pay_way)
    return str(refused.value)


class TestBeforeTheSave:
    def test_a_payment_lands(self, then):
        order = with_link(an_order(viva()))
        then(
            lambda: settle_checkout_session(
                order.pk,
                session_id="cs_1",
                payment_intent_id="pi_1",
                captured=order.calculate_order_total_amount(),
            )
        )

        assert _refused(order, cash()) == pay_way_change.PAID

        order.refresh_from_db()
        assert order.pay_way_key == "VIVA_WALLET"
        assert order.payment_status == PaymentStatus.COMPLETED

    def test_the_customer_opens_another_page(self, then):
        order = with_link(an_order(viva()))
        then(lambda: with_link(Order.objects.get(pk=order.pk), LINK, "2222"))

        assert _refused(order, cash()) == pay_way_change.CHANGED_MEANWHILE

        assert row(order)["pay_way_key"] == "VIVA_WALLET"

    def test_another_person_changes_it(self, then):
        order = with_link(an_order(viva()))
        theirs = transfer()
        then(lambda: Order.objects.filter(pk=order.pk).update(pay_way=theirs))

        assert _refused(order, cash()) == pay_way_change.CHANGED_MEANWHILE

        assert row(order)["pay_way_id"] == theirs.pk

    @pytest.mark.parametrize(
        ("now", "to", "says"),
        [
            (cash, transfer, pay_way_change.HAS_VOUCHER),
            (transfer, viva, pay_way_change.NOT_OFFERED),
        ],
        ids=["the cash differs", "to an online payment"],
    )
    def test_its_voucher_is_asked_for(self, now, to, says, monkeypatch):
        """Judged again once the order and its shipment are locked."""
        order = an_order(now(), courier="acs")
        pay_way_id = order.pay_way_id
        add_shipment(order, "acs", None)
        lock = pay_way_change.lock_cart_for_order_id

        def asked_first(order_id):
            AcsShipment.objects.filter(order=order).update(
                metadata={"mint_started_at": timezone.now().isoformat()}
            )
            return lock(order_id)

        monkeypatch.setattr(
            pay_way_change, "lock_cart_for_order_id", asked_first
        )
        new = to()

        with FakeVivaApi(), pytest.raises(PayWayNotChangedError) as refused:
            change(order, new)

        assert str(refused.value) == says
        assert row(order)["pay_way_id"] == pay_way_id


@pytest.mark.parametrize("to", [cash, viva], ids=["cash", "another card way"])
def test_a_page_asked_for_before_the_change_is_never_handed_out(to):
    """The customer asked for a page, and Viva made it, while staff saved the
    change: its link would be a second way to pay for the order."""
    order = an_order(viva())
    new = to()

    def made_as_staff_save(*_args, **_kwargs):
        change(order, new)
        return True, {
            "session_id": LINK,
            "checkout_url": "https://viva.example/pay",
            "status": "created",
            "provider": "viva_wallet",
            "expires_at": timezone.now() + timedelta(minutes=30),
        }

    with FakeVivaApi():
        provider = VivaWalletPaymentProvider()
        with (
            patch.object(
                provider, "create_checkout_session", made_as_staff_save
            ),
            pytest.raises(OrderChangedDuringPaymentError),
        ):
            PaymentStartService.open_hosted_checkout(
                order,
                provider,
                success_url="https://shop.example/ok",
                cancel_url="https://shop.example/no",
                customer_email="buyer@example.com",
                description="",
                subscriber_id=None,
            )

    order.refresh_from_db()
    assert order.pay_way_id == new.pk
    assert "viva_order_codes" not in order.metadata


class TestTheSweepIsRunning:
    """It reads its orders once and asks a provider for each: minutes can pass
    until an order's turn comes."""

    @pytest.fixture
    def due(self):
        def order_of(payment_status: str) -> Order:
            order = with_link(
                an_order(viva(), payment_status=payment_status), minutes=-60
            )
            past = timezone.now() - timedelta(hours=1)
            Order.objects.filter(pk=order.pk).update(
                created_at=past, updated_at=past
            )
            return order

        return order_of

    @staticmethod
    def _keeps(order: Order, pay_way) -> None:
        order.refresh_from_db()
        assert (order.status, order.pay_way_id) == (
            OrderStatus.PENDING,
            pay_way.pk,
        )

    @pytest.mark.parametrize("payment_status", ["PENDING", "FAILED"])
    def test_staff_change_it_while_its_provider_is_asked(
        self, due, payment_status
    ):
        order, new = due(payment_status), cash()
        close = VivaWalletPaymentProvider.close_payment

        def staff_save(provider, swept):
            change(swept, new)
            return close(provider, swept)

        with (
            FakeVivaApi(payment_orders={LINK: 1}),
            patch.object(
                VivaWalletPaymentProvider, "close_payment", staff_save
            ),
        ):
            swept = auto_cancel_stuck_pending_orders()

        assert swept["canceled_pending"] + swept["canceled_failed"] == 0
        self._keeps(order, new)

    def test_or_change_it_and_back(self, due):
        """The order records the payment the sweep read, and its time to pay
        runs again."""
        order = due("PENDING")
        old, new = order.pay_way, viva()
        now = timezone.now()
        Order.objects.filter(pk=order.pk).update(
            created_at=now - timedelta(minutes=40),
            payment_hold_expires_at=now - timedelta(minutes=10),
        )
        close = VivaWalletPaymentProvider.close_payment

        def staff_save(provider, swept):
            change(swept, new)
            change(swept, old)
            return close(provider, swept)

        with (
            FakeVivaApi(payment_orders={LINK: 1}),
            patch.object(
                VivaWalletPaymentProvider, "close_payment", staff_save
            ),
        ):
            swept = auto_cancel_stuck_pending_orders()

        assert (swept["canceled_pending"], swept["errors"]) == (0, 0)
        self._keeps(order, old)

    def test_or_when_nobody_can_be_asked(self, due, monkeypatch):
        """A store without the provider's credentials."""
        order, new = due("PENDING"), cash()
        ended = payment_hold.hold_ended

        def staff_save(swept, now=None):
            monkeypatch.setattr(payment_hold, "hold_ended", ended)
            Order.objects.filter(pk=swept.pk).update(pay_way=new)
            return ended(swept, now)

        monkeypatch.setattr(payment_hold, "hold_ended", staff_save)

        assert auto_cancel_stuck_pending_orders()["canceled_pending"] == 0
        self._keeps(order, new)

    def test_or_after_its_pay_way_was_deleted(self, due):
        """A failed order of no pay way is the sweep's too."""
        order, new = due("FAILED"), cash()
        Order.objects.filter(pk=order.pk).update(
            pay_way=None, updated_at=timezone.now() - timedelta(hours=1)
        )
        select = payment_hold.expired_failed_payment_orders

        class AsStaffSave:
            """The sweep's orders, one changed once they were read."""

            def filter(self, **kwargs):
                self.found = select().filter(**kwargs)
                return self

            def select_related(self, *names):
                return self

            def iterator(self):
                read = list(self.found.select_related("pay_way"))
                Order.objects.filter(pk=order.pk).update(pay_way=new)
                return iter(read)

        with patch.object(
            payment_hold,
            "expired_failed_payment_orders",
            lambda _now: AsStaffSave(),
        ):
            assert auto_cancel_stuck_pending_orders()["canceled_failed"] == 0
        self._keeps(order, new)


@pytest.mark.django_db(transaction=True)
def test_its_shipment_is_locked_while_it_is_written():
    """A carrier path that writes the shipment alone waits for the change, or
    the sum it stamped would be written over."""
    order = an_order(cash(), courier="acs")
    add_shipment(order, "acs", None)
    new = transfer()
    schema = connection.schema_name
    failures: list[BaseException] = []

    def write_the_shipment() -> None:
        with schema_context(schema), transaction.atomic():
            AcsShipment.objects.select_for_update(nowait=True).get(order=order)

    follow = ShippingService.follow_pay_way

    def while_it_is_written(changed: Order) -> None:
        in_thread(write_the_shipment, failures).finish(WAIT)
        follow(changed)

    with patch.object(ShippingService, "follow_pay_way", while_it_is_written):
        change(order, new)

    [refused] = failures
    assert isinstance(refused.__cause__, psycopg.errors.LockNotAvailable)
    assert row(order)["pay_way_id"] == new.pk


@pytest.mark.django_db(transaction=True)
def test_a_sweep_beside_the_save_leaves_the_order():
    """The change is written and not committed yet: the sweep, on a connection
    of its own, still reads an unpaid card order."""
    order = with_link(an_order(viva()), minutes=-60)
    Order.objects.filter(pk=order.pk).update(
        created_at=timezone.now() - timedelta(minutes=70)
    )
    new = cash()
    schema = connection.schema_name
    swept: list[dict[str, int]] = []
    failures: list[BaseException] = []

    def sweep() -> None:
        with schema_context(schema):
            swept.append(auto_cancel_stuck_pending_orders())

    follow = ShippingService.follow_pay_way

    def while_it_is_written(changed: Order) -> None:
        in_thread(sweep, failures).finish(WAIT)
        follow(changed)

    with (
        FakeVivaApi(payment_orders={LINK: 1}),
        patch.object(ShippingService, "follow_pay_way", while_it_is_written),
    ):
        change(order, new)

    assert failures == []
    assert [(run["canceled_pending"], run["errors"]) for run in swept] == [
        (0, 0)
    ]
    order.refresh_from_db()
    assert (order.status, order.pay_way_id) == (OrderStatus.PENDING, new.pk)


@pytest.mark.django_db(transaction=True)
def test_a_checkout_of_its_cart_waits_and_leaves_the_order():
    """The customer changes something and orders again as staff save: the
    checkout would replace the order, which it still reads as unpaid."""
    checkout = GuestCheckout()
    order = checkout.order()
    request = checkout.request(street="Stadiou")
    new = cash()
    schema = connection.schema_name
    failures: list[BaseException] = []
    waited: list[bool] = []
    customers: list[Worker] = []

    def order_again() -> None:
        with schema_context(schema):
            checkout.order_of(request)

    follow = ShippingService.follow_pay_way

    def while_it_is_written(changed: Order) -> None:
        customer = in_thread(order_again, failures)
        waited.append(customer.blocked_within(WAIT))
        customers.append(customer)
        follow(changed)

    with (
        FakeVivaApi(),
        patch.object(ShippingService, "follow_pay_way", while_it_is_written),
    ):
        change(order, new)
        for customer in customers:
            customer.finish(WAIT)

    assert waited == [True]
    # What they ordered again left the cart with the order staff confirmed.
    assert [type(failure) for failure in failures] == [CartNotReadyError]
    order.refresh_from_db()
    assert (order.status, order.pay_way_id) == (OrderStatus.PENDING, new.pk)
