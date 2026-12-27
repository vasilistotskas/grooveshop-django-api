"""Stripe's ``payment_intent.payment_failed`` and
``payment_intent.requires_action``: a refused card and a 3D Secure prompt.

Inside the hosted page of an open Checkout Session neither ends the payment,
and the order does not hold the intent yet (``Order.payment_id`` is written
when it is paid). The order is found by the binding in the intent's metadata
(``order.payments.payment_binding``), its history gets one line for the event
that staff read, and nothing else of it changes. Only the intent the order
holds changes ``payment_status``.
"""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from django.contrib.admin import site
from django.core import mail
from django.db import transaction
from django.utils import timezone, translation
from djstripe.models import Event

from giftcard.enum import GiftCardPurchaseStatus
from giftcard.factories import GiftCardPurchaseFactory
from order.admin.order_inlines import OrderHistoryInline
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models import Order, OrderHistory
from order.models.order import PAYMENT_SUBMITTED_KEY
from order.models.payment_transaction import PaymentTransaction
from order.payments.payment_binding import PaymentPurpose, binding_metadata
from order.privacy import _redacted_copy
from order.signals import order_confirmed
from order.tasks.periodic import auto_cancel_stuck_pending_orders
from order.webhooks.stripe.checkout import handle_stripe_checkout_completed
from order.webhooks.stripe.payments import (
    handle_stripe_payment_failed,
    handle_stripe_payment_requires_action,
    handle_stripe_payment_succeeded,
)
from pay_way.factories import PayWayFactory
from tests.utils.concurrency import in_thread

pytestmark = pytest.mark.django_db

INTENT = "pi_now"
OLD_INTENT = "pi_old"
SESSION = "cs_now"

REFUSED = f"A payment attempt was refused - Payment ID: {INTENT}"
PROMPTED = (
    "Payment requires additional action (3D Secure, etc.) - "
    f"Payment ID: {INTENT}"
)

BOTH = pytest.mark.parametrize(
    "handler",
    [handle_stripe_payment_failed, handle_stripe_payment_requires_action],
    ids=["refused", "prompted"],
)


def _event(event_id: str, **payload: object) -> Mock:
    event = Mock(spec=Event)
    event.id = event_id
    event.livemode = False
    event.data = {"object": payload}
    return event


def _attempt(
    event_id: str, order: Order, *, intent: str = INTENT, **payload: object
) -> Mock:
    """An event about an intent the server bound to *order*."""
    return _event(
        event_id,
        id=intent,
        metadata=binding_metadata(PaymentPurpose.ORDER, order.uuid),
        **payload,
    )


def _order(**kwargs) -> Order:
    # An order paid on delivery is confirmed, and mailed about, when it is made.
    kwargs.setdefault("pay_way", PayWayFactory.create_online_payment("stripe"))
    kwargs.setdefault("num_order_items", 0)
    kwargs.setdefault("status", OrderStatus.PENDING)
    kwargs.setdefault("payment_status", PaymentStatus.PENDING)
    kwargs.setdefault("payment_id", "")
    kwargs.setdefault("metadata", {})
    return OrderFactory(**kwargs)


def _row(order: Order) -> dict[str, object]:
    """Every column of the order as stored."""
    return Order.objects.filter(pk=order.pk).values().get()


def _lines(order: Order) -> list[dict[str, str]]:
    """The notes about payment attempts, by event."""
    return [
        {key: value[key] for key in ("note", "stripe_event_id")}
        for value in OrderHistory.objects.filter(
            order=order,
            change_type="NOTE",
            new_value__stripe_event_id__isnull=False,
        )
        .order_by("new_value__stripe_event_id")
        .values_list("new_value", flat=True)
    ]


def _on_the_page(order: Order) -> str:
    """The order's one line as its page shows it, in the active language."""
    [line] = OrderHistory.objects.filter(
        order=order, new_value__stripe_event_id__isnull=False
    )
    return str(OrderHistoryInline(Order, site).description_display(line))


def _payment_rows(order: Order) -> list[tuple[dict, dict]]:
    return list(
        OrderHistory.objects.filter(order=order, change_type="PAYMENT")
        .order_by("id")
        .values_list("previous_value", "new_value")
    )


@contextmanager
def _logged(caplog) -> Generator[None]:
    """What is logged from here on, not what making the order logged."""
    caplog.clear()
    with caplog.at_level(logging.INFO):
        yield


def _levels(caplog, text: str) -> list[int]:
    return [r.levelno for r in caplog.records if text in r.getMessage()]


class TestAnIntentTheOrderDoesNotHold:
    @pytest.mark.parametrize(
        ("error", "note"),
        [
            (
                {
                    "code": "card_declined",
                    "decline_code": "insufficient_funds",
                    "charge": "ch_1",
                    "message": "Your card has insufficient funds.",
                    "payment_method": {
                        "billing_details": {"name": "Nikos Ioannou"},
                        "card": {"last4": "9995", "exp_year": 2030},
                    },
                },
                f"{REFUSED}, charge: ch_1, reason: insufficient_funds",
            ),
            (
                {"code": "payment_intent_authentication_failure"},
                f"{REFUSED}, reason: payment_intent_authentication_failure",
            ),
            (None, REFUSED),
        ],
        ids=["declined", "3ds-failed", "no-reason"],
    )
    def test_a_refused_card_leaves_a_line_and_changes_nothing(
        self, caplog, django_capture_on_commit_callbacks, error, note
    ):
        order = _order()
        before = _row(order)
        event = _attempt("evt_1", order, last_payment_error=error)

        with (
            _logged(caplog),
            django_capture_on_commit_callbacks() as told,
        ):
            handle_stripe_payment_failed(sender=None, event=event)
            handle_stripe_payment_failed(sender=None, event=event)

        assert _lines(order) == [{"note": note, "stripe_event_id": "evt_1"}]
        assert _row(order) == before
        assert _payment_rows(order) == []
        assert told == []
        assert mail.outbox == []
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize("payment_status", list(PaymentStatus))
    def test_a_prompt_leaves_a_line_and_changes_nothing(
        self, caplog, django_capture_on_commit_callbacks, payment_status
    ):
        order = _order(payment_status=payment_status)
        before = _row(order)
        event = _attempt("evt_1", order)

        with (
            _logged(caplog),
            django_capture_on_commit_callbacks() as told,
        ):
            handle_stripe_payment_requires_action(sender=None, event=event)
            handle_stripe_payment_requires_action(sender=None, event=event)

        assert _lines(order) == [{"note": PROMPTED, "stripe_event_id": "evt_1"}]
        assert _row(order) == before
        assert told == []
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_each_card_tried_and_the_prompt_after_it_has_its_line(self):
        order = _order()

        for event_id in ("evt_1", "evt_2"):
            handle_stripe_payment_failed(
                sender=None, event=_attempt(event_id, order)
            )
        handle_stripe_payment_requires_action(
            sender=None, event=_attempt("evt_3", order)
        )

        assert _lines(order) == [
            {"note": REFUSED, "stripe_event_id": "evt_1"},
            {"note": REFUSED, "stripe_event_id": "evt_2"},
            {"note": PROMPTED, "stripe_event_id": "evt_3"},
        ]

    def test_an_old_session_leaves_a_submitted_bank_debit_alone(self):
        order = _order(metadata={"stripe_checkout_session_id": SESSION})
        handle_stripe_checkout_completed(
            sender=None,
            event=_event(
                "evt_submitted",
                id=SESSION,
                payment_intent=INTENT,
                payment_status="unpaid",
                metadata={"order_id": str(order.pk)},
            ),
        )
        before = _row(order)
        assert before["payment_status"] == PaymentStatus.PENDING
        assert (
            before["metadata"][PAYMENT_SUBMITTED_KEY]["session_id"] == SESSION
        )

        handle_stripe_payment_failed(
            sender=None, event=_attempt("evt_late", order, intent=OLD_INTENT)
        )

        assert _row(order) == before
        assert [line["stripe_event_id"] for line in _lines(order)] == [
            "evt_late"
        ]

    def test_a_refusal_keeps_the_stock_no_longer(self):
        """The hold and its grace are over: the sweep cancels the order, whose
        last card was refused a moment ago."""
        order = _order(
            payment_hold_expires_at=timezone.now() - timedelta(minutes=6)
        )

        handle_stripe_payment_failed(
            sender=None, event=_attempt("evt_1", order)
        )
        with patch(
            "order.payments.stripe_provider.tenant_credentials.stripe_credentials",
            return_value={
                "secret_key": "sk_test_dummy",
                "publishable_key": "pk_test_dummy",
                "live_mode": False,
            },
        ):
            result = auto_cancel_stuck_pending_orders()

        assert result["canceled_pending"] == 1
        assert _row(order)["status"] == OrderStatus.CANCELED

    @BOTH
    def test_a_line_that_cannot_be_written_brings_the_event_again(
        self, handler
    ):
        """dj-stripe keeps the event only when the receiver returns: the error
        leaves it, so Stripe delivers the event again."""
        order = _order()
        event = _attempt("evt_1", order)

        with (
            patch.object(
                OrderHistory, "log_note", side_effect=RuntimeError("lock")
            ),
            pytest.raises(RuntimeError, match="lock"),
        ):
            handler(sender=None, event=event)
        handler(sender=None, event=event)

        assert len(_lines(order)) == 1


class TestTheLineOnTheOrdersPage:
    @pytest.mark.parametrize(
        ("error", "el", "en"),
        [
            (
                {"decline_code": "stolen_card", "charge": "ch_1"},
                (
                    "Η Stripe απέρριψε μια προσπάθεια πληρωμής: η κάρτα έχει "
                    "δηλωθεί κλεμμένη. Πληρωμή: pi_now. Χρέωση: ch_1."
                ),
                (
                    "Stripe refused a payment attempt: the card is reported "
                    "stolen. Payment: pi_now. Charge: ch_1."
                ),
            ),
            (
                {"code": "card_velocity_exceeded"},
                (
                    "Η Stripe απέρριψε μια προσπάθεια πληρωμής: "
                    "card_velocity_exceeded. Πληρωμή: pi_now."
                ),
                (
                    "Stripe refused a payment attempt: card_velocity_exceeded. "
                    "Payment: pi_now."
                ),
            ),
            (
                None,
                "Η Stripe απέρριψε μια προσπάθεια πληρωμής. Πληρωμή: pi_now.",
                "Stripe refused a payment attempt. Payment: pi_now.",
            ),
        ],
        ids=["words", "stripes-code", "no-reason"],
    )
    def test_a_refusal_in_the_readers_language(self, error, el, en):
        order = _order()
        handle_stripe_payment_failed(
            sender=None,
            event=_attempt("evt_1", order, last_payment_error=error),
        )

        with translation.override("el"):
            assert _on_the_page(order) == el
        with translation.override("en"):
            assert _on_the_page(order) == en

    def test_a_prompt_in_the_readers_language(self):
        order = _order()
        handle_stripe_payment_requires_action(
            sender=None, event=_attempt("evt_1", order)
        )

        with translation.override("el"):
            assert _on_the_page(order) == (
                "Η Stripe ζήτησε από τον πελάτη ένα ακόμη βήμα, όπως 3D "
                "Secure. Πληρωμή: pi_now."
            )
        with translation.override("en"):
            assert _on_the_page(order) == (
                "Stripe asked the customer for one more step, such as 3D "
                "Secure. Payment: pi_now."
            )

    def test_a_line_from_before_stays_as_it_is(self):
        order = _order()
        OrderHistory.log_note(order=order, note=PROMPTED, stripe_event_id="e")

        assert _on_the_page(order) == PROMPTED

    def test_an_erasure_leaves_its_codes(self):
        """A reason the customer typed can equal one of them."""
        order = _order()
        handle_stripe_payment_failed(
            sender=None, event=_attempt("evt_1", order)
        )
        value = OrderHistory.objects.get(
            order=order, new_value__stripe_event_id="evt_1"
        ).new_value

        assert _redacted_copy(value, ["refused"], emails=True) == value


@pytest.mark.django_db(transaction=True)
def test_one_event_delivered_twice_at_once_leaves_one_line():
    """The second delivery waits for the order's row, and then finds the line
    of the first."""
    order = _order()
    event = _attempt("evt_1", order)
    failures: list[BaseException] = []

    with transaction.atomic():
        handle_stripe_payment_failed(sender=None, event=event)
        second = in_thread(
            lambda: handle_stripe_payment_failed(sender=None, event=event),
            failures,
        )
        waited = second.blocked_within(10)
    second.finish(30)

    assert failures == []
    assert _lines(order) == [{"note": REFUSED, "stripe_event_id": "evt_1"}]
    assert waited


class TestTheIntentTheOrderHolds:
    @pytest.mark.parametrize("kept", ["mark", "line"])
    @BOTH
    def test_an_event_told_before_does_nothing(self, handler, kept):
        """Told while the order held the intent (the mark), or before it did
        (the line)."""
        order = _order(
            payment_id=INTENT,
            payment_status=PaymentStatus.PROCESSING,
            metadata=(
                {"webhook_processed_evt_1": True} if kept == "mark" else {}
            ),
        )
        if kept == "line":
            OrderHistory.log_note(
                order=order, note=REFUSED, stripe_event_id="evt_1"
            )
        before, lines = _row(order), _lines(order)

        handler(sender=None, event=_event("evt_1", id=INTENT))

        assert _row(order) == before
        assert _lines(order) == lines
        assert _payment_rows(order) == []

    def test_a_refusal_fails_the_payment(self, caplog):
        order = _order(payment_id=INTENT)
        event = _event("evt_1", id=INTENT)

        with _logged(caplog):
            handle_stripe_payment_failed(sender=None, event=event)
            handle_stripe_payment_failed(sender=None, event=event)

        stored = _row(order)
        assert stored["payment_status"] == PaymentStatus.FAILED
        assert stored["status"] == OrderStatus.PENDING
        assert _payment_rows(order) == [
            (
                {"payment_status": "PENDING"},
                {"payment_status": "FAILED", "payment_id": INTENT},
            )
        ]
        assert _lines(order) == []
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize(
        "payment_status",
        [
            PaymentStatus.FAILED,
            PaymentStatus.COMPLETED,
            PaymentStatus.REFUNDED,
            PaymentStatus.PARTIALLY_REFUNDED,
            PaymentStatus.CANCELED,
        ],
    )
    def test_a_refusal_that_changes_no_status_leaves_its_line(
        self, caplog, payment_status
    ):
        order = _order(payment_id=INTENT, payment_status=payment_status)

        with _logged(caplog):
            handle_stripe_payment_failed(
                sender=None, event=_event("evt_1", id=INTENT)
            )

        assert _row(order)["payment_status"] == payment_status
        assert _payment_rows(order) == []
        assert _lines(order) == [{"note": REFUSED, "stripe_event_id": "evt_1"}]
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize("payment_status", list(PaymentStatus))
    def test_a_prompt_moves_only_a_payment_in_progress(self, payment_status):
        order = _order(payment_id=INTENT, payment_status=payment_status)
        before = _row(order)

        handle_stripe_payment_requires_action(
            sender=None, event=_event("evt_1", id=INTENT)
        )

        stored = _row(order)
        assert _lines(order) == [{"note": PROMPTED, "stripe_event_id": "evt_1"}]
        if payment_status == PaymentStatus.PROCESSING:
            assert stored["payment_status"] == PaymentStatus.PENDING
        else:
            assert stored == before


_NATURAL = ("refused_1", "refused_2", "prompt", "old", "succeeded", "completed")
#: Each event first, last and on either side of every other one.
ORDERS = [
    way[start:] + way[:start]
    for way in (_NATURAL, _NATURAL[::-1])
    for start in range(len(_NATURAL))
]


@pytest.mark.parametrize("arrival", ORDERS, ids="-".join)
def test_any_order_of_arrival_ends_paid_once(arrival):
    """Two refused cards, a prompt and the payment of one session, and the
    late failure of an older one, each delivered twice."""
    order = _order(
        num_order_items=1, metadata={"stripe_checkout_session_id": SESSION}
    )
    total = order.calculate_order_total_amount()
    cents = round(total.amount * 100)
    deliveries = {
        "refused_1": (handle_stripe_payment_failed, _attempt("evt_1", order)),
        "refused_2": (handle_stripe_payment_failed, _attempt("evt_2", order)),
        "prompt": (
            handle_stripe_payment_requires_action,
            _attempt("evt_3", order),
        ),
        "old": (
            handle_stripe_payment_failed,
            _attempt("evt_4", order, intent=OLD_INTENT),
        ),
        "succeeded": (
            handle_stripe_payment_succeeded,
            _attempt("evt_5", order, amount_received=cents, currency="eur"),
        ),
        "completed": (
            handle_stripe_checkout_completed,
            _event(
                "evt_6",
                id=SESSION,
                payment_intent=INTENT,
                payment_status="paid",
                amount_total=cents,
                currency="eur",
                metadata={"order_id": str(order.pk)},
            ),
        ),
    }
    confirmed = Mock()
    order_confirmed.connect(confirmed, weak=False)
    try:
        with patch(
            "shipping.services.ShippingService.dispatch_create_shipment_task"
        ):
            for name in arrival * 2:
                handler, event = deliveries[name]
                handler(sender=None, event=event)
    finally:
        order_confirmed.disconnect(confirmed)

    stored = _row(order)
    assert stored["payment_status"] == PaymentStatus.COMPLETED
    assert stored["status"] == OrderStatus.PROCESSING
    assert stored["payment_id"] == INTENT
    assert [
        (row.kind, row.provider_reference, row.amount)
        for row in PaymentTransaction.objects.filter(order=order)
    ] == [("CHARGE", INTENT, total)]
    assert [
        (previous["payment_status"], new["payment_status"])
        for previous, new in _payment_rows(order)
    ] == [("PENDING", "COMPLETED")]
    assert confirmed.call_count == 1
    assert _lines(order) == [
        {"note": REFUSED, "stripe_event_id": "evt_1"},
        {"note": REFUSED, "stripe_event_id": "evt_2"},
        {"note": PROMPTED, "stripe_event_id": "evt_3"},
        {
            "note": REFUSED.replace(INTENT, OLD_INTENT),
            "stripe_event_id": "evt_4",
        },
    ]


class TestAGiftCardPurchase:
    @pytest.mark.parametrize("status", list(GiftCardPurchaseStatus))
    @BOTH
    def test_is_found_in_any_status(self, caplog, handler, status):
        purchase = GiftCardPurchaseFactory(payment_id=INTENT, status=status)
        event = _event(
            "evt_1",
            id=INTENT,
            metadata=binding_metadata(PaymentPurpose.GIFT_CARD, purchase.uuid),
        )

        with _logged(caplog):
            handler(sender=None, event=event)
            handler(sender=None, event=event)

        purchase.refresh_from_db()
        fails = (
            handler is handle_stripe_payment_failed
            and status == GiftCardPurchaseStatus.PENDING
        )
        assert purchase.status == (
            GiftCardPurchaseStatus.FAILED if fails else status
        )
        assert _levels(caplog, f"Gift card purchase {purchase.uuid}") == [
            logging.INFO,
            logging.INFO,
        ]
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        binding_metadata(PaymentPurpose.ORDER, uuid4()),
        binding_metadata(PaymentPurpose.GIFT_CARD, uuid4()),
    ],
    ids=["none", "empty", "order", "gift-card"],
)
@BOTH
def test_an_event_that_names_nothing_of_this_store_is_an_error(
    caplog, handler, metadata
):
    with _logged(caplog):
        handler(
            sender=None, event=_event("evt_1", id=INTENT, metadata=metadata)
        )

    assert _levels(caplog, f"Order not found for payment_intent: {INTENT}") == [
        logging.ERROR
    ]
    assert not OrderHistory.objects.exists()


@BOTH
def test_a_malformed_event_is_dropped(caplog, handler):
    with _logged(caplog):
        handler(sender=None, event=_event("evt_1"))

    assert len(_levels(caplog, "Malformed payment_intent.")) == 1
