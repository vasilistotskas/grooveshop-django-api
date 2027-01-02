"""Changing the pay way ends the payment the customer could still make (#1565).

Staff send a card order for cash while its payment page is open: paid there,
the order was paid twice, online and at the door. The old payment is read and
ended at its provider first, and the change is refused whenever that cannot be
said for certain.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
import requests
import stripe
from django.utils import timezone
from django.utils.formats import date_format
from djstripe.models import Event

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PayWayNotChangedError
from order.lifecycle import pay_way_change
from order.models.order import PAYMENT_SUBMITTED_KEY, Order
from order.models.payment_transaction import PaymentTransaction
from order.payments import payment_hold
from order.payments.payment_binding import PaymentPurpose, binding_metadata
from order.webhooks.stripe.checkout import (
    handle_stripe_checkout_completed,
    handle_stripe_checkout_expired,
)
from order.webhooks.stripe.payments import handle_stripe_payment_failed
from order.webhooks.viva.payments import _handle_payment_failed
from pay_way.models import PayWay
from tests.integration.order.pay_way_change.support import (
    CANCELED,
    EXPIRED,
    LINK,
    PENDING,
    TXN,
    an_order,
    cash,
    change,
    listed,
    paid_at_viva,
    row,
    stripe_way,
    transfer,
    viva,
    with_link,
)
from tests.utils.fake_stripe import FakeStripeClient
from tests.utils.viva import FakeVivaApi

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("vouchers")]

NO_CREDENTIALS = dict.fromkeys(
    ("merchant_id", "api_key", "client_id", "client_secret", "source_code"), ""
) | {"live_mode": False}

#: What an order paid through Stripe is changed to.
EACH_WAY = pytest.mark.parametrize(
    "to", [cash, viva, stripe_way], ids=["cash", "viva", "another of Stripe"]
)


def _refused(order: Order, pay_way: PayWay) -> str:
    with pytest.raises(PayWayNotChangedError) as refused:
        change(order, pay_way)
    return str(refused.value)


class TestThePaymentIsEnded:
    @pytest.mark.parametrize("tried", ["PENDING", "FAILED", "PROCESSING"])
    def test_a_viva_link_that_works(self, tried):
        order = with_link(an_order(viva(), payment_status=tried))

        with FakeVivaApi(
            payment_orders={LINK: PENDING}, by_order_code=listed("E")
        ) as api:
            change(order, cash())

        assert api.payment_orders == {LINK: CANCELED}
        order.refresh_from_db()
        assert order.pay_way_key == "PAY_ON_DELIVERY"
        # A late event of the old payment still finds the order.
        assert order.metadata["viva_order_codes"] == [LINK]

    @pytest.mark.parametrize("state", [EXPIRED, CANCELED])
    def test_one_that_works_no_more_is_only_read(self, state):
        order = with_link(an_order(viva()), minutes=-10)

        with FakeVivaApi(payment_orders={LINK: state}) as api:
            change(order, cash())

        assert api.canceled_payment_orders == []
        assert row(order)["pay_way_key"] == "PAY_ON_DELIVERY"

    def test_an_order_whose_page_was_never_opened_asks_nobody(self):
        order = an_order(viva())

        with FakeVivaApi() as api:
            change(order, cash())

        assert api.sent == []
        assert row(order)["pay_way_key"] == "PAY_ON_DELIVERY"

    @pytest.mark.usefixtures("stripe_credentials")
    def test_a_stripe_session_and_the_intent_of_an_older_order(self):
        order = an_order(
            stripe_way(),
            payment_id="pi_older",
            metadata={"stripe_checkout_session_id": "cs_open"},
            payment_hold_expires_at=timezone.now() + timedelta(minutes=20),
        )
        fake = FakeStripeClient(session="open", intent="requires_action")

        with patch.object(stripe, "StripeClient", return_value=fake):
            change(order, cash())

        assert fake.ended == ["cs_open", "pi_older"]
        order.refresh_from_db()
        assert order.payment_id == f"offline_{order.uuid}"

    def test_from_one_provider_to_another(self):
        order = with_link(an_order(viva()))
        other = viva()

        with FakeVivaApi(payment_orders={LINK: PENDING}) as api:
            change(order, other)

        assert api.payment_orders == {LINK: CANCELED}
        assert row(order)["pay_way_id"] == other.pk


class TestAPaymentThatMayLandKeepsThePayWay:
    @pytest.mark.parametrize(
        ("answers", "says"),
        [
            pytest.param(
                {
                    "payment_orders": {LINK: PENDING},
                    "by_order_code": listed("A"),
                },
                pay_way_change.MAY_STILL_PAY,
                id="being paid",
            ),
            pytest.param(
                {
                    "payment_orders": {LINK: PENDING},
                    "by_order_code": {LINK: (503, "down")},
                },
                pay_way_change.NO_ANSWER,
                id="transactions unreadable",
            ),
            pytest.param(
                {"payment_orders": {}},
                pay_way_change.NO_ANSWER,
                id="a link Viva does not know",
            ),
        ],
    )
    def test_nothing_changes(self, answers, says):
        order = with_link(an_order(viva()))
        before = row(order)

        with FakeVivaApi(**answers) as api:
            assert _refused(order, cash()) == says

        assert api.canceled_payment_orders == []
        assert row(order) == before

    @pytest.mark.parametrize(
        ("answer", "says"),
        [
            ("refused", pay_way_change.MAY_STILL_PAY),
            ("silent", pay_way_change.NO_ANSWER),
        ],
    )
    def test_an_end_viva_does_not_confirm(self, answer, says, monkeypatch):
        order = with_link(an_order(viva()))
        before = row(order)
        api = FakeVivaApi(payment_orders={LINK: PENDING})
        answers = api._payment_order

        def payment_order(request, path):
            if request.method != "DELETE":
                return answers(request, path)
            if answer == "silent":
                raise requests.ReadTimeout
            return 200, {"Success": False, "ErrorCode": 1}

        monkeypatch.setattr(api, "_payment_order", payment_order)

        with api:
            assert _refused(order, cash()) == says

        assert row(order) == before

    @pytest.mark.usefixtures("stripe_credentials")
    def test_a_bank_debit_that_takes_days(self):
        order = an_order(
            stripe_way(), metadata={"stripe_checkout_session_id": "cs_1"}
        )
        fake = FakeStripeClient(session="complete", intent="processing")

        with patch.object(stripe, "StripeClient", return_value=fake):
            assert _refused(order, cash()) == pay_way_change.TAKES_DAYS

        order.refresh_from_db()
        assert order.pay_way_key == "STRIPE"
        assert order.metadata[PAYMENT_SUBMITTED_KEY]["session_id"] == "cs_1"

    @pytest.mark.usefixtures("stripe_credentials")
    def test_one_that_was_refused_since_is_forgotten(self):
        """The next checkout of the cart and the next change read the mark as
        a debit still on its way."""
        order = an_order(
            stripe_way(),
            metadata={
                "stripe_checkout_session_id": "cs_1",
                PAYMENT_SUBMITTED_KEY: {"session_id": "cs_1"},
            },
        )
        fake = FakeStripeClient(
            session="complete", intent="requires_payment_method"
        )

        with patch.object(stripe, "StripeClient", return_value=fake):
            change(order, cash())

        assert PAYMENT_SUBMITTED_KEY not in row(order)["metadata"]


class TestAPaymentThatLanded:
    """Its webhook may be lost: what the provider took is settled now."""

    def test_the_order_goes_on_as_paid(self, vouchers):
        order = with_link(an_order(viva()))

        with FakeVivaApi(**paid_at_viva(order)):
            assert _refused(order, cash()) == pay_way_change.PAID_NOW

        order.refresh_from_db()
        assert order.pay_way_key == "VIVA_WALLET"
        assert (order.status, order.payment_status, order.payment_id) == (
            OrderStatus.PROCESSING,
            PaymentStatus.COMPLETED,
            TXN,
        )
        assert order.confirmed_at is not None
        assert vouchers == [order.pk]

    def test_one_of_another_amount_waits_for_a_decision(self):
        order = with_link(an_order(viva()))

        with FakeVivaApi(**paid_at_viva(order, short_by=1)):
            assert _refused(order, cash()) == pay_way_change.OTHER_AMOUNT

        order.refresh_from_db()
        assert order.pay_way_key == "VIVA_WALLET"
        assert payment_hold.awaits_payment_review(order)


class TestNobodyCanBeAsked:
    """The store took the provider's credentials out, or the pay way is gone:
    the page works until its own expiry, and then nobody can pay."""

    @staticmethod
    def _says(order: Order) -> str:
        ends = order.payment_hold_expires_at + timedelta(minutes=5)
        return pay_way_change.NOBODY_TO_ASK % {
            "time": date_format(
                timezone.localtime(ends), "SHORT_DATETIME_FORMAT"
            )
        }

    def test_credentials_taken_out_while_the_page_works(self):
        order = with_link(an_order(viva()))
        before = row(order)

        with patch(
            "tenant.credentials.viva_wallet_credentials",
            return_value=NO_CREDENTIALS,
        ):
            assert _refused(order, cash()) == self._says(order)

        assert row(order) == before

    def test_and_once_it_works_no_more(self):
        order = with_link(an_order(viva()), minutes=-6)

        with patch(
            "tenant.credentials.viva_wallet_credentials",
            return_value=NO_CREDENTIALS,
        ):
            change(order, cash())

        assert row(order)["pay_way_key"] == "PAY_ON_DELIVERY"

    @pytest.mark.parametrize("now", [None, cash], ids=["deleted", "cash"])
    def test_a_page_opened_before_the_order_lost_its_pay_way(self, now):
        order = with_link(an_order(now and now()))
        before = row(order)

        assert _refused(order, transfer()) == self._says(order)
        assert row(order) == before

        order = with_link(order, minutes=-6)
        change(order, transfer())
        assert row(order)["pay_way_key"] == "BANK_TRANSFER"

    @pytest.mark.parametrize(
        "now", [None, stripe_way], ids=["deleted", "no credentials"]
    )
    def test_a_bank_debit_still_on_its_way(self, now):
        """It lands or fails in days, long after its page stopped working."""
        order = an_order(
            now and now(),
            metadata={
                "stripe_checkout_session_id": "cs_1",
                PAYMENT_SUBMITTED_KEY: {"session_id": "cs_1"},
            },
            payment_hold_expires_at=timezone.now() - timedelta(days=1),
        )
        before = row(order)

        with patch(
            "order.payments.stripe_provider.tenant_credentials"
            ".stripe_credentials",
            return_value={
                "secret_key": "",
                "publishable_key": "",
                "live_mode": False,
            },
        ):
            why = pay_way_change.NOBODY_KNOWS_ITS_END
            assert _refused(order, cash()) == why
            # The button says it before anyone tries.
            assert pay_way_change.why_not_changed(order) == why

        assert row(order) == before


class TestAnOrderThatNoLongerChanges:
    @pytest.mark.parametrize(
        ("fields", "says"),
        [
            ({"payment_status": "COMPLETED"}, pay_way_change.PAID),
            ({"payment_status": "PARTIALLY_REFUNDED"}, pay_way_change.PAID),
            ({"payment_status": "REFUNDED"}, pay_way_change.MONEY_WENT_BACK),
            (
                {"status": "CANCELED", "payment_status": "CANCELED"},
                pay_way_change.CLOSED,
            ),
            (
                {"status": "RETURNED", "payment_status": "CANCELED"},
                pay_way_change.CLOSED,
            ),
        ],
        ids=["paid", "part went back", "all went back", "canceled", "returned"],
    )
    def test_its_provider_is_not_asked(self, fields, says):
        order = with_link(an_order(viva(), **fields))
        before = row(order)

        with FakeVivaApi(payment_orders={LINK: PENDING}) as api:
            assert _refused(order, cash()) == says

        assert api.sent == []
        assert row(order) == before

    def test_one_that_holds_a_charge_of_another_amount(self):
        """Staff took it on all the same, so it waits for no review."""
        order = an_order(cash(), status=OrderStatus.PROCESSING)
        PaymentTransaction.objects.create(
            order=order,
            kind=PaymentTransactionKind.CHARGE,
            provider="viva_wallet",
            provider_reference=TXN,
            amount=order.calculate_order_total_amount() / 2,
        )

        assert _refused(order, transfer()) == pay_way_change.OTHER_AMOUNT


class TestALateEventOfTheOldPayment:
    """It comes minutes after the change, and is about a payment nobody can
    make any more: the customer would read of the new one what it says."""

    @staticmethod
    def _viva_reports_a_refused_card(
        order: Order, link: str = LINK
    ) -> str | None:
        """Viva's answer names the payment order the card was refused on."""
        return _handle_payment_failed(
            Order.objects.get(pk=order.pk),
            {},
            "another-transaction",
            reported=(PaymentStatus.FAILED, {"order_code": link}),
        )

    @pytest.mark.parametrize(
        "to",
        [[cash], [stripe_way], [viva], [cash, viva]],
        ids=["cash", "stripe", "another of Viva", "cash and back"],
    )
    @pytest.mark.usefixtures("stripe_credentials")
    def test_viva_fails_no_order_by_a_link_from_before(self, to):
        order = with_link(an_order(viva()))
        with FakeVivaApi(payment_orders={LINK: PENDING}):
            for way in to:
                change(order, way())

        assert self._viva_reports_a_refused_card(order) == "skipped"

        assert row(order)["payment_status"] == PaymentStatus.PENDING

    def test_viva_fails_it_by_a_link_opened_since(self):
        order = with_link(an_order(viva()))
        with FakeVivaApi(payment_orders={LINK: PENDING}):
            change(order, viva())
        order.refresh_from_db()
        since = "5555666677778888"
        with_link(order, LINK, since)

        assert self._viva_reports_a_refused_card(order, since) is None

        assert row(order)["payment_status"] == PaymentStatus.FAILED

    def test_an_order_whose_pay_way_was_deleted_still_fails(self):
        """Nobody changed it: its card was refused."""
        order = with_link(an_order(None))

        assert self._viva_reports_a_refused_card(order) is None

        assert row(order)["payment_status"] == PaymentStatus.FAILED

    @pytest.fixture
    def once_stripes(self, stripe_credentials):
        """An order changed from Stripe, whose session ended with its bank
        debit refused."""

        def changed_to(to) -> Order:
            order = an_order(
                stripe_way(),
                payment_id="pi_older",
                metadata={"stripe_checkout_session_id": "cs_1"},
            )
            fake = FakeStripeClient(
                session="complete", intent="requires_payment_method"
            )
            with (
                FakeVivaApi(),
                patch.object(stripe, "StripeClient", return_value=fake),
            ):
                change(order, to())
            return order

        return changed_to

    @staticmethod
    def _completes(order: Order, session: str, **said) -> None:
        """Stripe says that the buyer completed *session*."""
        event = Mock(spec=Event, id="evt_late", livemode=False)
        event.data = {
            "object": {
                "id": session,
                "payment_intent": "pi_debit",
                "metadata": {"order_id": str(order.pk)},
                **said,
            }
        }
        handle_stripe_checkout_completed(sender=None, event=event)

    @EACH_WAY
    def test_stripe_submits_none(self, to, once_stripes):
        """The session's completion can come last: taken for the order's own,
        it kept the order waiting for a debit that was refused."""
        order = once_stripes(to)

        self._completes(order, "cs_1", payment_status="unpaid")

        assert PAYMENT_SUBMITTED_KEY not in row(order)["metadata"]

    def test_stripe_submits_one_of_a_session_opened_since(self, once_stripes):
        order = once_stripes(stripe_way)
        order.refresh_from_db()
        order.metadata["stripe_checkout_session_id"] = "cs_2"
        order.save(update_fields=["metadata"])

        self._completes(order, "cs_2", payment_status="unpaid")

        submitted = row(order)["metadata"][PAYMENT_SUBMITTED_KEY]
        assert submitted["session_id"] == "cs_2"

    @EACH_WAY
    def test_one_that_was_paid_settles_the_order(self, to, once_stripes):
        """The money is there, whatever the pay way is now."""
        order = once_stripes(to)
        total = order.calculate_order_total_amount()

        self._completes(
            order,
            "cs_1",
            payment_status="paid",
            amount_total=round(total.amount * 100),
            currency="eur",
        )

        stored = row(order)
        assert (stored["payment_status"], stored["payment_id"]) == (
            PaymentStatus.COMPLETED,
            "pi_debit",
        )

    @EACH_WAY
    @pytest.mark.parametrize("intent", ["pi_older", "pi_debit"])
    def test_stripe_fails_none(self, to, intent, once_stripes):
        order = once_stripes(to)
        event = Mock(spec=Event, id="evt_late", livemode=False)
        event.data = {
            "object": {
                "id": intent,
                "metadata": binding_metadata(PaymentPurpose.ORDER, order.uuid),
            }
        }

        handle_stripe_payment_failed(sender=None, event=event)

        assert row(order)["payment_status"] == PaymentStatus.PENDING

    @EACH_WAY
    def test_stripe_expires_none(self, to, once_stripes):
        order = once_stripes(to)
        before = row(order)
        event = Mock(spec=Event, id="evt_late", livemode=False)
        event.data = {
            "object": {"id": "cs_1", "metadata": {"order_id": str(order.pk)}}
        }

        handle_stripe_checkout_expired(sender=None, event=event)

        after = row(order)
        assert after["payment_status"] == before["payment_status"]
        assert (
            after["payment_hold_expires_at"]
            == (before["payment_hold_expires_at"])
        )
