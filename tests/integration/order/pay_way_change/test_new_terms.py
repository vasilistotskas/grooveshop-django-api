"""An order with a changed pay way is as one that was placed with it: what it
waits for, whom it is announced to, its cart and its voucher (#1565, #1566).
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from cart.models.item import CartItem
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PayWayNotChangedError
from order.lifecycle import pay_way_change
from order.lifecycle.next_steps import payment_note
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments import payment_hold
from order.payments.start import PaymentStartService
from order.tasks.periodic import auto_cancel_stuck_pending_orders
from product.factories import ProductFactory
from tests.integration.order.pay_way_change.support import (
    LINK,
    PENDING,
    STAFF,
    an_order,
    cash,
    change,
    row,
    stripe_way,
    terminal,
    transfer,
    viva,
    with_link,
)
from tests.utils.guest_checkout import GuestCheckout
from tests.utils.viva import FakeVivaApi
from tests.utils.voucher_states import add_shipment

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("vouchers")]

#: Every task that announces an order, by whom it tells.
ANNOUNCEMENTS = {
    "customer": "order.tasks.email.send_order_confirmation_email",
    "team": "order.tasks.email.send_admin_new_order_email",
    "in-app note": (
        "order.communications.notifications.notify_order_created_live"
    ),
}


@pytest.fixture
def told():
    """Who was told of which order."""
    heard: list[tuple[str, int]] = []
    with ExitStack() as stack:
        for who, task in ANNOUNCEMENTS.items():
            stack.enter_context(
                patch(
                    f"{task}.apply_async",
                    side_effect=lambda args, who=who, **_kwargs: heard.append(
                        (who, *args)
                    ),
                )
            )
        yield heard


@pytest.fixture
def viva_answers():
    """A store with its Viva credentials, and no payment there."""
    with FakeVivaApi(payment_orders={LINK: PENDING}) as api:
        yield api


def _a_day_passes(order: Order) -> None:
    """Every window of an unpaid order is long over."""
    past = timezone.now() - timedelta(days=1)
    Order.objects.filter(pk=order.pk).update(created_at=past, updated_at=past)
    Order.objects.filter(
        pk=order.pk, payment_hold_expires_at__isnull=False
    ).update(payment_hold_expires_at=past)


@pytest.mark.usefixtures("viva_answers")
class TestToOneThatIsPaidLater:
    @pytest.mark.parametrize(
        ("to", "courier"),
        [(cash, "acs"), (transfer, None), (terminal, "boxnow")],
        ids=["cash", "transfer", "locker"],
    )
    def test_the_order_is_announced_and_stays(
        self, to, courier, told, vouchers
    ):
        order = an_order(viva(), courier=courier, payment_status="FAILED")
        with_link(order)
        new = to()
        told.clear()

        made = change(order, new)

        assert made.announced
        assert sorted(told) == [
            ("customer", order.pk),
            ("in-app note", order.pk),
            ("team", order.pk),
        ]
        assert vouchers == [order.pk]
        order.refresh_from_db()
        assert order.confirmed_at is not None
        assert (
            order.pay_way_id,
            order.status,
            order.payment_status,
            order.payment_id,
            order.payment_hold_expires_at,
            order.metadata["payment_type"],
        ) == (
            new.pk,
            OrderStatus.PENDING,
            PaymentStatus.PENDING,
            f"offline_{order.uuid}",
            None,
            new.settlement,
        )
        _a_day_passes(order)
        assert auto_cancel_stuck_pending_orders()["canceled_failed"] == 0
        assert row(order)["status"] == OrderStatus.PENDING

    def test_staff_read_who_changed_it(self):
        order = with_link(an_order(viva()))

        change(order, cash())

        assert [
            entry.new_value["note"]
            for entry in OrderHistory.objects.filter(
                order=order, change_type="NOTE"
            )
            if "Payment method" in entry.new_value["note"]
        ] == [
            (
                "Payment method changed from Viva Wallet to Pay On Delivery "
                f"by {STAFF}."
            )
        ]

    def test_an_announced_order_is_not_announced_again(self, told, vouchers):
        order = an_order(cash())
        confirmed_at = order.confirmed_at
        told.clear()
        vouchers.clear()

        made = change(order, transfer())

        assert not made.announced
        assert told == []
        assert vouchers == []
        assert row(order)["confirmed_at"] == confirmed_at

    def test_back_and_forth_asks_for_the_voucher_again(self, told, vouchers):
        """Its request of the order's placement was refused while it waited
        for an online payment."""
        order = an_order(cash())
        change(order, viva())
        told.clear()
        vouchers.clear()

        change(order, transfer())

        assert told == []
        assert vouchers == [order.pk]

    def test_a_shipped_order_asks_for_no_voucher(self, vouchers):
        order = an_order(viva(), status=OrderStatus.SHIPPED)

        change(order, cash())

        assert vouchers == []


@pytest.mark.usefixtures("viva_answers")
class TestItsCart:
    def test_the_lines_leave_it_as_when_an_order_is_placed(self):
        checkout = GuestCheckout()
        order = with_link(checkout.order())
        kept = CartItem.objects.create(
            cart=checkout.cart, product=ProductFactory(), quantity=1
        )

        change(order, cash())

        assert list(checkout.cart.items.all()) == [kept]

    @pytest.mark.parametrize(
        "through", [(transfer,), (viva, transfer)], ids=["once", "and back"]
    )
    def test_what_was_added_since_an_announced_order_stays(self, through):
        """Its lines left the cart as it was placed: the same product in it
        now is for another order, which a payment must not take out."""
        checkout = GuestCheckout()
        order = checkout.order(pay_way=cash())
        assert order.confirmed_at is not None
        cart = type(checkout.cart).objects.create(user=None)
        order.metadata["cart_snapshot"]["cart_uuid"] = str(cart.uuid)
        order.save(update_fields=["metadata"])
        since = CartItem.objects.create(
            cart=cart, product=checkout.product, quantity=1
        )

        for to in through:
            change(order, to())

        assert list(cart.items.all()) == [since]
        assert row(order)["metadata"]["cart_lines_taken"] is True

    def test_the_next_checkout_leaves_the_order_alone(self):
        checkout = GuestCheckout()
        order = with_link(checkout.order())
        change(order, cash())
        checkout.cart = type(checkout.cart).objects.create(user=None)
        order.refresh_from_db()
        order.metadata["cart_snapshot"]["cart_uuid"] = str(checkout.cart.uuid)
        order.save(update_fields=["metadata"])
        # Back to an online one: still no order of a repeated checkout.
        change(order, viva())
        checkout.item = CartItem.objects.create(
            cart=checkout.cart, product=checkout.product, quantity=1
        )

        new = checkout.order(street="Stadiou")

        assert new.pk != order.pk
        assert row(order)["status"] == OrderStatus.PENDING


@pytest.mark.usefixtures("viva_answers")
class TestToAnOnlineOne:
    def test_the_customer_has_time_to_pay(self, told, vouchers):
        """Counted from the order's creation alone, the next sweep would
        cancel it before the customer heard that they can pay."""
        order = an_order(cash())
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(minutes=50)
        )
        order.refresh_from_db()
        told.clear()
        vouchers.clear()

        made = change(order, viva())

        assert not made.announced
        assert (told, vouchers) == ([], [])
        order.refresh_from_db()
        assert order.payment_id is None
        assert order.payment_hold_expires_at == (
            order.created_at + timedelta(minutes=60)
        )
        assert auto_cancel_stuck_pending_orders()["canceled_pending"] == 0
        # What the payment endpoint asks before it opens a page.
        provider = PaymentStartService.hosted_checkout_provider(order)
        assert PaymentStartService._close_open_intent(order, provider)

    @pytest.mark.usefixtures("stripe_credentials")
    def test_to_stripe_no_payment_is_in_the_way(self):
        """``offline_…`` is no payment to close before a page opens."""
        order = an_order(cash())

        change(order, stripe_way())

        order.refresh_from_db()
        provider = PaymentStartService.hosted_checkout_provider(order)
        assert PaymentStartService._close_open_intent(order, provider)

    def test_and_it_is_canceled_unpaid_after_it(self):
        order = an_order(cash())
        change(order, viva())
        _a_day_passes(order)

        auto_cancel_stuck_pending_orders()

        assert row(order)["status"] == OrderStatus.CANCELED


class TestWhatIsOffered:
    """Read from the order as it is, for the dialog and for the change."""

    @pytest.fixture(autouse=True)
    def _store(self, viva_answers, stripe_credentials):
        self.ways = {
            "viva": viva(),
            "stripe": stripe_way(),
            "cash": cash(),
            "terminal": terminal(),
            "transfer": transfer(active=False),
        }

    def _offered(self, order: Order) -> set[str]:
        names = {way.pk: name for name, way in self.ways.items()}
        return {
            names[way.pk]
            for way in pay_way_change.offered_pay_ways(order)
            if way.pk in names
        }

    @pytest.mark.parametrize(
        ("courier", "offered"),
        [
            ("acs", {"stripe", "cash", "transfer"}),
            ("boxnow", {"stripe", "terminal", "transfer"}),
            ("flat_rate", {"stripe", "cash", "transfer"}),
            (None, {"stripe", "cash", "terminal", "transfer"}),
        ],
    )
    def test_what_the_courier_can_do(self, courier, offered):
        """Not the one it has, and one switched off at checkout too."""
        order = an_order(self.ways["viva"], courier=courier)

        assert self._offered(order) == offered

    @pytest.mark.parametrize(
        ("age", "status", "online"),
        [
            (0, "PENDING", {"viva", "stripe"}),
            # A Stripe page works for 31 minutes at least.
            (35, "PENDING", {"viva"}),
            (61, "PENDING", set()),
            (0, "PROCESSING", set()),
        ],
        ids=["new", "half an hour old", "an hour old", "being prepared"],
    )
    def test_an_online_one_only_while_it_can_be_paid(self, age, status, online):
        order = an_order(self.ways["cash"], status=status)
        order.created_at = timezone.now() - timedelta(minutes=age)

        assert self._offered(order) == {"terminal", "transfer"} | online

    def test_none_whose_provider_the_store_has_no_credentials_for(self):
        order = an_order(self.ways["cash"])

        with patch(
            "order.payments.viva_provider.VivaWalletPaymentProvider"
            ".is_configured_for_tenant",
            return_value=False,
        ):
            assert self._offered(order) == {"terminal", "transfer", "stripe"}

    @pytest.mark.parametrize("voucher", ["live", "claim", "unknown"])
    def test_a_voucher_keeps_what_it_collects(self, voucher):
        order = an_order(self.ways["cash"], courier="acs")
        add_shipment(order, "acs", voucher)
        other_cash = cash()

        offered = pay_way_change.offered_pay_ways(order)

        assert other_cash in offered
        assert {way.settlement for way in offered} == {"courier_cash"}
        with pytest.raises(PayWayNotChangedError) as refused:
            change(order, self.ways["transfer"])
        assert str(refused.value) == pay_way_change.HAS_VOUCHER
        change(order, other_cash)
        assert row(order)["pay_way_id"] == other_cash.pk

    @pytest.mark.parametrize("voucher", ["live", "claim", "unknown"])
    def test_a_voucher_keeps_an_order_from_an_online_payment(self, voucher):
        """Its voucher moves it to PROCESSING, where nobody can pay it online
        and the sweep does not look."""
        order = an_order(self.ways["transfer"], courier="acs")
        assert self._offered(order) == {"viva", "stripe", "cash"}
        add_shipment(order, "acs", voucher)

        assert self._offered(order) == set()
        for to, says in (
            # Canceling the voucher would bring staff no further.
            ("viva", pay_way_change.NOT_OFFERED),
            ("cash", pay_way_change.HAS_VOUCHER),
        ):
            with pytest.raises(PayWayNotChangedError) as refused:
                change(order, self.ways[to])
            assert str(refused.value) == says
        assert row(order)["pay_way_id"] == self.ways["transfer"].pk

    @pytest.mark.parametrize(
        ("other", "says"),
        [
            ("cash", pay_way_change.HAS_VOUCHER),
            ("viva", pay_way_change.NOTHING_FITS),
        ],
    )
    def test_why_an_order_with_a_voucher_has_no_other(self, other, says):
        order = an_order(self.ways["transfer"], courier="acs")
        add_shipment(order, "acs", "live")
        type(order.pay_way).objects.exclude(
            pk__in=(order.pay_way_id, self.ways[other].pk)
        ).delete()

        assert pay_way_change.why_not_changed(order) == says

    def test_a_canceled_voucher_keeps_nothing(self):
        order = an_order(self.ways["cash"], courier="acs")
        add_shipment(order, "acs", "canceled")

        change(order, self.ways["transfer"])

        assert row(order)["pay_way_id"] == self.ways["transfer"].pk

    def test_a_choice_that_is_not_offered_changes_nothing(self):
        order = an_order(self.ways["cash"], courier="acs")
        before = row(order)

        for way in (self.ways["terminal"], self.ways["cash"]):
            with pytest.raises(PayWayNotChangedError) as refused:
                change(order, way)
            assert str(refused.value) == pay_way_change.NOT_OFFERED

        assert row(order) == before


@pytest.mark.parametrize("payment", ["PENDING", "FAILED", "PROCESSING"])
def test_an_order_for_cash_is_not_collected_yet(payment):
    """Orders changed before this step kept the failure of their card."""
    order = an_order(cash(), payment_status=payment)

    assert payment_note(order) == (
        "It is paid on delivery, and not collected yet."
    )


def test_a_refused_card_is_told_of_an_order_still_paid_online():
    order = an_order(viva(), payment_status="FAILED")

    assert payment_note(order) == (
        "Its payment is not recorded as received: Failed."
    )


def test_the_deadline_the_storefront_shows_is_gone():
    order = with_link(an_order(viva(), payment_status="FAILED"), minutes=-60)
    with FakeVivaApi(payment_orders={LINK: 1}):
        change(order, cash())

    order.refresh_from_db()
    assert payment_hold.decided_by(order) is None
    assert not payment_hold.awaiting_payment(order)
