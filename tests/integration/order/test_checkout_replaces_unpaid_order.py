"""A changed checkout replaces its cart's unpaid order (#694).

A cart has at most one unpaid online order. A shopper who goes back,
changes something and orders again gets a new order, and the earlier one is
canceled, but only once its provider confirmed, read back, that nobody can
pay it. An earlier order that was paid, may still be, or could not be read
stays as it is, and the new one is refused (``payment_in_progress``).

Viva answers as its demo environment did on 2026-12-06
(``tests.utils.viva.FakeVivaApi``). What it does with a cancel during a
payment was not measured, so no test here assumes it.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
import stripe
from django.core import mail
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting
from rest_framework.test import APIClient

from cart.models.cart import Cart
from cart.models.item import CartItem
from order.checkout import supersede
from order.checkout.attribution import AttributionInput
from order.checkout.service import CheckoutService
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import (
    CartNotReadyError,
    OrderTotalChangedError,
    PaymentInProgressError,
)
from order.models.history import OrderHistory
from order.models.order import AMOUNT_MISMATCH_FLAG, Order
from order.payments import payment_hold, viva_settlement
from order.payments.start import PaymentStartService
from order.tasks.email import alert_payment_after_cancel_task
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories import PromotionFactory
from region.factories import RegionFactory
from tests.utils.checkout import priced, quoted_body
from tests.utils.concurrency import in_thread, race
from tests.utils.guest_checkout import STOCK, GuestCheckout
from tests.utils.legal import shown_legal_documents
from tests.utils.viva import FakeVivaApi, verified_payment

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

LINK = "1111222233334444"
PENDING, EXPIRED, CANCELED, PAID = 0, 1, 2, 3


def _with_link(order: Order, *codes: str) -> Order:
    """*order* with Viva payment orders opened for it, as
    ``open_hosted_checkout`` records them."""
    order.metadata["viva_order_codes"] = list(codes)
    order.payment_hold_expires_at = timezone.now() + timedelta(minutes=20)
    order.save(update_fields=["metadata", "payment_hold_expires_at"])
    return order


def _unpaid() -> list[int]:
    return list(
        Order.objects.holding_stock_for_online_payment()
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def _state(order: Order) -> tuple:
    row = Order.objects.get(pk=order.pk)
    return (
        row.status,
        row.payment_status,
        row.payment_hold_expires_at,
        row.metadata,
    )


def _cash_on_delivery():
    return PayWayFactory(
        provider_code="cod",
        settlement=PaySettlement.COURIER_CASH,
        active=True,
        cost=Money(Decimal(0), "EUR"),
        free_threshold=Money(Decimal(0), "EUR"),
    )


def _transactions(*rows: dict) -> tuple[int, dict]:
    return 200, {"Transactions": list(rows), "Success": True}


class TestTheEarlierOrderIsReplaced:
    @pytest.mark.parametrize("change", ["address", "quantity", "pay way"])
    def test_its_link_is_canceled_and_its_stock_goes_to_the_new_order(
        self, change
    ):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order(), LINK)
        choices, units = {}, 1
        if change == "address":
            choices = {"street": "Stadiou"}
        elif change == "pay way":
            choices = {"pay_way": _cash_on_delivery()}
        else:
            units = 3
            CartItem.objects.filter(pk=checkout.item.pk).update(quantity=3)

        with FakeVivaApi(payment_orders={LINK: PENDING}) as viva:
            new = checkout.order(**choices)

        assert viva.payment_orders == {LINK: CANCELED}
        earlier.refresh_from_db()
        assert (earlier.status, earlier.payment_status) == (
            OrderStatus.CANCELED,
            PaymentStatus.CANCELED,
        )
        assert new.pk != earlier.pk
        assert new.status == OrderStatus.PENDING
        assert checkout.stock() == STOCK - units, "the stock was held twice"

    def test_staff_read_which_order_replaced_it_and_the_customer_nothing(self):
        checkout = GuestCheckout()
        earlier = checkout.order()
        mail.outbox.clear()

        new = checkout.order(street="Stadiou")

        earlier.refresh_from_db()
        assert (
            earlier.metadata["cancellation"]["reason"]
            == supersede.REPLACED_REASON
        )
        notes = [
            row.new_value["note"]
            for row in OrderHistory.objects.filter(
                order=earlier, change_type="NOTE"
            )
        ]
        assert (
            f"Replaced by order {new.pk}: the customer changed the checkout "
            "and ordered again before paying."
        ) in notes
        assert mail.outbox == []

    def test_an_order_with_no_link_asks_no_provider(self):
        checkout = GuestCheckout()
        earlier = checkout.order()

        with FakeVivaApi() as viva:
            new = checkout.order(street="Stadiou")

        assert viva.sent == []
        assert _unpaid() == [new.pk]
        assert earlier.pk != new.pk

    def test_the_last_units_pass_to_the_new_order(self):
        checkout = GuestCheckout()
        type(checkout.product).objects.filter(pk=checkout.product.pk).update(
            stock=1
        )
        checkout.reserve()
        _with_link(checkout.order(), LINK)

        with FakeVivaApi(payment_orders={LINK: PENDING}):
            checkout.reserve()
            new = checkout.order(street="Stadiou")

        assert _unpaid() == [new.pk]
        assert checkout.stock() == 0

    def test_it_does_not_count_towards_the_customers_limit(self):
        Setting.objects.update_or_create(
            name="ORDER_MAX_UNPAID_ONLINE_ORDERS",
            defaults={"value_type": "int", "value_int": 1},
        )
        checkout = GuestCheckout()
        checkout.order()

        new = checkout.order(street="Stadiou")

        assert _unpaid() == [new.pk]

    def test_every_unpaid_order_of_the_cart_is_replaced(self):
        """Two carts of one shopper, merged at sign-in, bring one each."""
        checkout = GuestCheckout()
        first = _with_link(checkout.order(), LINK)
        snapshot = first.metadata["cart_snapshot"]
        first.metadata["cart_snapshot"] = {**snapshot, "cart_uuid": "other"}
        first.save(update_fields=["metadata"])
        second = _with_link(checkout.order(street="Stadiou"), "2222")
        first.metadata["cart_snapshot"] = snapshot
        first.save(update_fields=["metadata"])
        assert _unpaid() == [first.pk, second.pk]

        with FakeVivaApi(
            payment_orders={LINK: PENDING, "2222": PENDING}
        ) as viva:
            new = checkout.order(street="Panepistimiou")

        assert viva.payment_orders == {LINK: CANCELED, "2222": CANCELED}
        assert _unpaid() == [new.pk]
        assert checkout.stock() == STOCK - 1

    def test_the_new_order_is_what_its_shopper_was_shown(self):
        """The earlier order took the last gift, so the quote shows none.
        The gift coming back must not make the order another cart."""
        checkout = GuestCheckout()
        gift = ProductFactory.create(
            stock=1, active=True, num_images=0, num_reviews=0
        )
        Setting.objects.update_or_create(
            name="PROMOTIONS_ENABLED",
            defaults={"value_type": "bool", "value_bool": True},
        )
        promotion = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            benefit_type=BenefitType.FREE_GIFT,
            get_quantity=1,
        )
        promotion.get_products.add(gift)
        earlier = checkout.order()
        assert earlier.items.filter(product=gift).exists()

        new = checkout.order(street="Stadiou")

        assert not new.items.filter(product=gift).exists()
        gift.refresh_from_db()
        assert gift.stock == 1

    def test_an_agents_order_is_left_alone(self):
        checkout = GuestCheckout()
        agents = CheckoutService.create_order_from_cart(
            **priced(
                legal_acceptance=checkout.acceptance,
                cart=checkout.cart,
                shipping_address=checkout.address(),
                pay_way=checkout.viva,
                attribution=AttributionInput(agent_protocol="ucp"),
            )
        )

        new = checkout.order(street="Stadiou")

        assert _unpaid() == [agents.pk, new.pk]


class TestAnOrderThatMayBePaidIsKept:
    @pytest.mark.parametrize(
        ("viva", "canceled"),
        [
            pytest.param({"payment_orders": {LINK: PAID}}, [], id="paid"),
            pytest.param(
                {
                    "payment_orders": {LINK: PENDING},
                    "by_order_code": {
                        LINK: _transactions(
                            {
                                "TransactionId": "t",
                                "StatusId": "F",
                                "Amount": 13.0,
                            }
                        )
                    },
                },
                [],
                id="paid, and its state not there yet",
            ),
            pytest.param(
                {
                    "payment_orders": {LINK: PENDING},
                    "by_order_code": {
                        LINK: _transactions(
                            {
                                "TransactionId": "t",
                                "StatusId": "A",
                                "Amount": 13.0,
                            }
                        )
                    },
                },
                [],
                id="being paid",
            ),
            pytest.param({"payment_orders": {}}, [], id="unknown to Viva"),
            pytest.param(
                {
                    "payment_orders": {LINK: PENDING},
                    "by_order_code": {LINK: (500, "error")},
                },
                [],
                id="transactions unreadable",
            ),
        ],
    )
    def test_the_new_order_is_refused_and_nothing_changes(self, viva, canceled):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order(), LINK)
        before = _state(earlier)

        with FakeVivaApi(**viva) as api, pytest.raises(PaymentInProgressError):
            checkout.order(street="Stadiou")

        assert api.canceled_payment_orders == canceled
        assert _state(earlier) == before
        assert Order.objects.count() == 1
        assert checkout.stock() == STOCK - 1

    @pytest.mark.parametrize(
        "after_the_cancel", ["refused", "no answer", "still payable", "paid"]
    )
    def test_a_cancel_viva_does_not_confirm(
        self, after_the_cancel, monkeypatch
    ):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order(), LINK)
        before = _state(earlier)
        api = FakeVivaApi(payment_orders={LINK: PENDING})
        answer = api._payment_order

        def payment_order(request, path):
            if request.method != "DELETE":
                return answer(request, path)
            if after_the_cancel == "refused":
                return 200, {"Success": False, "ErrorCode": 1}
            if after_the_cancel == "no answer":
                raise requests.ReadTimeout
            if after_the_cancel == "paid":
                api.by_order_code[LINK] = _transactions(
                    {"TransactionId": "t", "StatusId": "F", "Amount": 13.0}
                )
                return answer(request, path)
            return 200, {"Success": True, "ErrorCode": 0}

        monkeypatch.setattr(api, "_payment_order", payment_order)

        with api, pytest.raises(PaymentInProgressError):
            checkout.order(street="Stadiou")

        assert api.canceled_payment_orders == [LINK]
        if after_the_cancel == "refused":
            assert api.sent[-1].method == "DELETE", "its body was not read"
        assert _state(earlier) == before
        assert Order.objects.count() == 1

    @pytest.mark.parametrize("decided", ["processing", "amount mismatch"])
    def test_a_payment_the_order_knows_of(self, decided):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order(), LINK)
        if decided == "processing":
            earlier.payment_status = PaymentStatus.PROCESSING
        else:
            earlier.metadata[AMOUNT_MISMATCH_FLAG] = {"expected": "1"}
        earlier.save(update_fields=["payment_status", "metadata"])

        with (
            FakeVivaApi(payment_orders={LINK: PENDING}) as viva,
            pytest.raises(PaymentInProgressError),
        ):
            checkout.order(street="Stadiou")

        assert viva.sent == []
        assert _unpaid() == [earlier.pk]

    def test_a_declined_card_does_not_keep_it(self):
        checkout = GuestCheckout()
        _with_link(checkout.order(), LINK)

        with FakeVivaApi(
            payment_orders={LINK: PENDING},
            by_order_code={
                LINK: _transactions(
                    {"TransactionId": "t", "StatusId": "E", "Amount": 13.0}
                )
            },
        ):
            new = checkout.order(street="Stadiou")

        assert _unpaid() == [new.pk]

    @pytest.mark.parametrize("hold_ended", [False, True])
    def test_a_store_that_lost_its_credentials_waits_for_the_hold(
        self, hold_ended
    ):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order(), LINK)
        if hold_ended:
            Order.objects.filter(pk=earlier.pk).update(
                payment_hold_expires_at=timezone.now()
                - payment_hold.MAX_GRACE
                - timedelta(minutes=1)
            )

        with patch(
            "tenant.credentials.viva_wallet_credentials",
            return_value=dict.fromkeys(
                (
                    "merchant_id",
                    "api_key",
                    "client_id",
                    "client_secret",
                    "source_code",
                ),
                "",
            )
            | {"live_mode": False},
        ):
            if not hold_ended:
                with pytest.raises(PaymentInProgressError):
                    checkout.order(street="Stadiou")
                assert _unpaid() == [earlier.pk]
                return
            new = checkout.order(street="Stadiou")
        assert _unpaid() == [new.pk]


class TestNoLinkIsCanceledForAnOrderThatIsRefused:
    """Every refusal of the new order comes before the provider is asked."""

    def test_a_changed_total(self):
        checkout = GuestCheckout()
        _with_link(checkout.order(), LINK)
        request = checkout.request(street="Stadiou")
        type(checkout.product).objects.filter(pk=checkout.product.pk).update(
            price=Money(Decimal("11.00"), "EUR")
        )
        request["expected_cart_digest"] = checkout.request(street="Stadiou")[
            "expected_cart_digest"
        ]

        with FakeVivaApi() as viva, pytest.raises(OrderTotalChangedError):
            CheckoutService.create_order_from_cart(**request)

        assert viva.sent == []

    def test_too_little_stock(self):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order(), LINK)
        CartItem.objects.filter(pk=checkout.item.pk).update(quantity=STOCK + 1)

        with FakeVivaApi() as viva, pytest.raises(CartNotReadyError) as refused:
            checkout.order()

        assert refused.value.insufficient_stock
        assert viva.sent == []
        assert _unpaid() == [earlier.pk]


def _session(status: str, payment_status="unpaid", intent=None):
    return SimpleNamespace(
        id="cs_1",
        status=status,
        payment_status=payment_status,
        payment_intent=SimpleNamespace(status=intent) if intent else None,
    )


class TestStripe:
    @pytest.fixture(autouse=True)
    def _credentials(self):
        with patch(
            "order.payments.stripe_provider.tenant_credentials"
            ".stripe_credentials",
            return_value={
                "secret_key": "sk_test_dummy",
                "publishable_key": "pk_test_dummy",
                "live_mode": False,
            },
        ):
            yield

    def _checkout(self, *, payment_id=""):
        checkout = GuestCheckout()
        pay_way = PayWayFactory.create_online_payment("stripe")
        earlier = checkout.order(pay_way=pay_way)
        earlier.metadata["stripe_checkout_session_id"] = "cs_1"
        earlier.payment_id = payment_id
        earlier.payment_hold_expires_at = timezone.now() + timedelta(minutes=20)
        earlier.save(
            update_fields=["metadata", "payment_id", "payment_hold_expires_at"]
        )
        return checkout, pay_way, earlier

    def test_an_open_session_is_expired(self):
        checkout, pay_way, _earlier = self._checkout()

        with patch.object(
            stripe.checkout.Session, "expire", return_value=_session("expired")
        ) as expire:
            new = checkout.order(pay_way=pay_way, street="Stadiou")

        expire.assert_called_once_with("cs_1", api_key="sk_test_dummy")
        assert _unpaid() == [new.pk]

    @pytest.mark.parametrize(
        ("found", "replaced"),
        [
            (_session("expired"), True),
            (_session("complete", "paid"), False),
            (_session("complete", intent="processing"), False),
            (_session("complete", intent="requires_payment_method"), True),
            (_session("open"), False),
        ],
        ids=["expired", "paid", "being paid", "failed for good", "open"],
    )
    def test_a_session_stripe_will_not_expire_is_read(self, found, replaced):
        checkout, pay_way, earlier = self._checkout()

        with (
            patch.object(
                stripe.checkout.Session,
                "expire",
                side_effect=stripe.InvalidRequestError("not open", None),
            ),
            patch.object(
                stripe.checkout.Session, "retrieve", return_value=found
            ),
        ):
            if replaced:
                new = checkout.order(pay_way=pay_way, street="Stadiou")
                assert _unpaid() == [new.pk]
            else:
                with pytest.raises(PaymentInProgressError):
                    checkout.order(pay_way=pay_way, street="Stadiou")
                assert _unpaid() == [earlier.pk]

    def test_stripe_out_of_reach(self):
        checkout, pay_way, earlier = self._checkout()

        with (
            patch.object(
                stripe.checkout.Session,
                "expire",
                side_effect=stripe.APIConnectionError("down"),
            ),
            pytest.raises(PaymentInProgressError),
        ):
            checkout.order(pay_way=pay_way, street="Stadiou")

        assert _unpaid() == [earlier.pk]

    @pytest.mark.parametrize("intent", ["canceled", "processing"])
    def test_the_orders_own_intent_is_canceled_too(self, intent):
        checkout, pay_way, earlier = self._checkout(payment_id="pi_1")

        with (
            patch.object(
                stripe.checkout.Session,
                "expire",
                return_value=_session("expired"),
            ),
            patch.object(
                stripe.PaymentIntent,
                "cancel",
                return_value=SimpleNamespace(status=intent),
            ),
        ):
            if intent == "canceled":
                new = checkout.order(pay_way=pay_way, street="Stadiou")
                assert _unpaid() == [new.pk]
            else:
                with pytest.raises(PaymentInProgressError):
                    checkout.order(pay_way=pay_way, street="Stadiou")
                assert _unpaid() == [earlier.pk]


class TestAStopBetweenTheCancelAndTheNewOrder:
    """The link is gone and the new order was never made."""

    @pytest.fixture
    def stopped(self, monkeypatch):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order(), LINK)
        end_payment = supersede.end_payment

        class Killed(BaseException):
            pass

        def end_and_die(order_id):
            end_payment(order_id)
            raise Killed

        with (
            monkeypatch.context() as patched,
            FakeVivaApi(payment_orders={LINK: PENDING}) as viva,
            pytest.raises(Killed),
        ):
            patched.setattr(supersede, "end_payment", end_and_die)
            checkout.order(street="Stadiou")
        assert viva.payment_orders == {LINK: CANCELED}
        return checkout, earlier

    def test_the_earlier_order_stands_and_its_hold_ends(self, stopped):
        checkout, earlier = stopped

        assert _unpaid() == [earlier.pk]
        assert checkout.stock() == STOCK - 1
        earlier.refresh_from_db()
        assert earlier.payment_hold_expires_at <= timezone.now()

    def test_the_same_checkout_resumes_it_with_a_new_link(self, stopped):
        checkout, earlier = stopped

        again = checkout.order()

        assert again.pk == earlier.pk
        assert PaymentStartService.refusal(again) is None

    def test_a_changed_checkout_replaces_it(self, stopped):
        checkout, _earlier = stopped

        with FakeVivaApi(payment_orders={LINK: CANCELED}) as viva:
            new = checkout.order(street="Stadiou")

        assert viva.canceled_payment_orders == []
        assert _unpaid() == [new.pk]


class TestALinkOpenedMeanwhile:
    @staticmethod
    def _opening_links(monkeypatch, order, links):
        """Another tab opens the next of *links* each time a payment of
        *order* was ended."""
        end_payment = supersede.end_payment
        opened = [LINK]

        def end_and_open(order_id):
            ended = end_payment(order_id)
            if link := next(links, None):
                opened.append(link)
                _with_link(Order.objects.get(pk=order.pk), *opened)
            return ended

        monkeypatch.setattr(supersede, "end_payment", end_and_open)

    def test_is_ended_before_the_order_is_canceled(self, monkeypatch):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order(), LINK)
        self._opening_links(monkeypatch, earlier, iter(["2222"]))

        with FakeVivaApi(
            payment_orders={LINK: PENDING, "2222": PENDING}
        ) as viva:
            new = checkout.order(street="Stadiou")

        assert viva.canceled_payment_orders == [LINK, "2222"]
        assert _unpaid() == [new.pk]

    def test_does_not_go_on_for_ever(self, monkeypatch):
        checkout = GuestCheckout()
        earlier = _with_link(checkout.order(), LINK)
        links = [str(n) for n in range(5000, 5010)]
        self._opening_links(monkeypatch, earlier, iter(links))

        with (
            FakeVivaApi(
                payment_orders=dict.fromkeys([LINK, *links], PENDING)
            ) as viva,
            pytest.raises(PaymentInProgressError),
        ):
            checkout.order(street="Stadiou")

        assert len(viva.canceled_payment_orders) == supersede.MAX_ROUNDS
        assert _unpaid() == [earlier.pk]


def test_a_payment_that_lands_after_the_cancel_is_booked_for_a_refund():
    """What the cancel could not stop (a bank still deciding): the money is
    on the canceled order, staff are told, and the new order stands."""
    checkout = GuestCheckout()
    earlier = _with_link(checkout.order(), LINK)
    with FakeVivaApi(payment_orders={LINK: PENDING}):
        new = checkout.order(street="Stadiou")

    with (
        patch(
            "order.payments.viva_settlement.verify_transaction",
            return_value=(
                PaymentStatus.COMPLETED,
                verified_payment(earlier, LINK),
            ),
        ),
        patch("order.signals.handlers.dispatch_on_commit") as queued,
    ):
        viva_settlement.apply_event(
            earlier,
            event_type_id=viva_settlement.VIVA_TRANSACTION_PAYMENT_CREATED,
            event_data={"StatusId": "F"},
            transaction_id="late",
            order_code=LINK,
            status_id="F",
            handle=viva_settlement.handle_payment_created,
            read=viva_settlement.read_payment_created,
        )

    earlier.refresh_from_db()
    assert (earlier.status, earlier.payment_status) == (
        OrderStatus.CANCELED,
        PaymentStatus.COMPLETED,
    )
    assert earlier in Order.objects.refund_owed()
    queued.assert_called_once_with(
        alert_payment_after_cancel_task,
        kwargs={
            "order_id": earlier.pk,
            "payment_id": "late",
            "payment_method": "viva_wallet",
        },
    )
    assert _unpaid() == [new.pk]
    assert Cart.objects.filter(pk=checkout.cart.pk).exists()
    assert checkout.stock() == STOCK - 1


@pytest.mark.django_db(transaction=True)
class TestOnRealConnections:
    @staticmethod
    def _rows_are_free(checkout) -> list[BaseException]:
        """What another session gets that asks for the cart, its orders and
        its product without waiting."""
        failures: list[BaseException] = []

        def lock_all():
            with transaction.atomic():
                list(
                    Cart.objects.filter(pk=checkout.cart.pk).select_for_update(
                        nowait=True
                    )
                )
                list(Order.objects.all().select_for_update(nowait=True))
                list(
                    type(checkout.product)
                    .objects.filter(pk=checkout.product.pk)
                    .select_for_update(nowait=True)
                )

        in_thread(lock_all, failures).finish(30)
        return failures

    def test_viva_is_asked_with_nothing_locked(self, monkeypatch):
        checkout = GuestCheckout()
        _with_link(checkout.order(), LINK)
        viva = FakeVivaApi(payment_orders={LINK: PENDING})
        answer, blocked = viva._payment_order, []

        def payment_order(request, path):
            blocked.extend(self._rows_are_free(checkout))
            return answer(request, path)

        monkeypatch.setattr(viva, "_payment_order", payment_order)

        with viva:
            new = checkout.order(street="Stadiou")

        assert viva.canceled_payment_orders == [LINK]
        assert blocked == []
        assert _unpaid() == [new.pk]

    def test_two_different_checkouts_at_once_leave_one_order(self):
        """Both end the earlier link; the second to commit then replaces
        the first one's order too."""
        checkout = GuestCheckout()
        _with_link(checkout.order(), LINK)
        requests_ = [
            checkout.request(street="Stadiou"),
            checkout.request(street="Panepistimiou"),
        ]

        with FakeVivaApi(payment_orders={LINK: PENDING}):
            placed, raised = race(
                lambda: (
                    CheckoutService.create_order_from_cart(**requests_.pop()).pk
                )
            )

        assert not raised, raised
        assert len(set(placed)) == 2
        assert len(_unpaid()) == 1
        assert _unpaid()[0] in placed
        assert checkout.stock() == STOCK - 1, "the stock was held twice"

    def test_one_changed_checkout_sent_twice_places_one_order(self):
        checkout = GuestCheckout()
        _with_link(checkout.order(), LINK)

        with FakeVivaApi(payment_orders={LINK: PENDING}):
            placed, raised = race(lambda: checkout.order(street="Stadiou").pk)

        assert not raised, raised
        assert len(set(placed)) == 1
        assert _unpaid() == [placed[0]]
        assert checkout.stock() == STOCK - 1


@pytest.mark.usefixtures("checkout_legal_documents")
def test_the_endpoint_answers_409_payment_in_progress(documented):
    checkout = GuestCheckout()
    earlier = _with_link(checkout.order(), LINK)
    address = checkout.address(street="Stadiou")
    client = APIClient()
    headers = {
        "HTTP_X_CART_ID": str(checkout.cart.uuid),
        "HTTP_X_LANGUAGE": "en",
    }
    body = {
        "payWayId": checkout.viva.id,
        "termsAccepted": True,
        "legalDocuments": shown_legal_documents("en"),
        "firstName": address["first_name"],
        "lastName": address["last_name"],
        "email": address["email"],
        "street": address["street"],
        "streetNumber": address["street_number"],
        "city": address["city"],
        "zipcode": address["zipcode"],
        "countryId": address["country_id"],
        "regionId": RegionFactory(country=checkout.country).alpha,
        "phone": address["phone"],
    }

    with FakeVivaApi(payment_orders={LINK: PAID}):
        response = client.post(
            reverse("order-list"),
            quoted_body(client, body, **headers),
            format="json",
            **headers,
        )

    assert response.status_code == 409, response.json()
    documented(response, "/api/v1/order", "post")
    assert response.json() == {
        "detail": (
            "An earlier order from this cart may already be paid, so no new "
            "order was placed. If you paid, wait for its confirmation. If "
            "you did not, try again in a few minutes, or contact the store."
        ),
        "error": {"type": "invalid_order_data"},
        "code": "payment_in_progress",
    }
    assert response["Retry-After"] == "10"
    assert _unpaid() == [earlier.pk]
