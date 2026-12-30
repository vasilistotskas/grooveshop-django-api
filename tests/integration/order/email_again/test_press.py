"""A press of "Send an email again", and the claim that lets one mail out.

What a press does:

===============================================  ==============================
The press                                        What goes out
===============================================  ==============================
One                                              one, to the address now
A second, from the same dialog                   nothing more
A second person's, from a dialog opened before   nothing more
While another task sends the email               nothing
Its task is gone for good                        one: the press takes it over
... and the old copy shows up after all          nothing more
... after the new send was given back: a press's nothing
... after the new send was given back: an event's one, which nobody had got
From a new dialog, once it was sent              one more
The address corrected since the dialog opened    nothing
An address that takes no email, or none          nothing, and what to do
An order whose customer's data was erased        nothing
The order moved on before the task ran           nothing, and a line that says so
===============================================  ==============================
"""

from __future__ import annotations

from datetime import timedelta
from html import unescape
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import transaction
from django.utils import formats, timezone, translation

from emails.models import EmailLog, EmailSuppression
from emails.status import Status
from order.communications.email_claim import NOTE_OF_EMAIL, SENT
from order.communications.send_again import (
    NotSentAgain,
    send_again,
    why_none,
)
from order.enum.status import OrderStatus
from order.models import Order, OrderHistory
from order.tasks.shipping_email import send_shipping_notification_email
from tests.integration.order.email_again.support import (
    ADDRESS,
    CARD,
    CORRECTED,
    OTHER,
    PART_BACK,
    RECEIVED,
    STAFF,
    TRANSPORT,
    UNPAID,
    a_credit,
    a_receipt,
    a_refund,
    a_shipped_order,
    an_order,
    choices,
    lines,
    offered_by,
    press,
    press_with_no_worker,
    quiet,
    sent_to,
    suppress,
)
from tests.utils.concurrency import in_thread
from tests.utils.mail import multipart_email


@pytest.mark.django_db
class TestOnePress:
    def test_it_goes_to_the_corrected_address(self):
        """The case of the issue: the first one failed, staff correct the
        address, and the customer is told."""
        order = a_shipped_order()
        with patch(TRANSPORT, side_effect=OSError("relay down")):
            send_shipping_notification_email.apply(
                args=[order.pk], retries=3, task_id=OTHER
            )
        Order.objects.filter(pk=order.pk).update(email=CORRECTED)

        press(order, "order.shipped")

        assert sent_to() == [CORRECTED]
        [shipped] = [
            e for e in offered_by(order) if e.type_key == "order.shipped"
        ]
        assert (shipped.state, shipped.last.status, shipped.last.to) == (
            SENT,
            Status.SENT,
            CORRECTED,
        )
        name = "shipping_notification_email_sent"
        assert [
            (line[NOTE_OF_EMAIL], line["to"], line.get("status"))
            for line in lines(order)
        ] == [
            (name, ADDRESS, "failed"),
            (name, CORRECTED, None),
            (name, CORRECTED, "sent"),
        ]
        assert lines(order)[1]["by"] == STAFF
        assert (
            EmailLog.objects.get(uuid=lines(order)[2]["log"]).status
            == Status.SENT
        )

    @pytest.mark.parametrize("language", ["el", "en"])
    @pytest.mark.parametrize(
        ("make", "type_key", "said"),
        [
            (
                lambda language: an_order(
                    payment=UNPAID, language_code=language
                ),
                RECEIVED,
                {
                    "en": "We are sending you the confirmation of the order "
                    "you placed on ",
                    "el": "Σας στέλνουμε ξανά την επιβεβαίωση της παραγγελίας "
                    "που κάνατε στις ",
                },
            ),
            (
                lambda language: a_shipped_order(language_code=language),
                "order.shipped",
                {
                    "en": "It shows your order as it is today.",
                    "el": "Δείχνει την παραγγελία σας όπως είναι σήμερα.",
                },
            ),
            *(
                (
                    lambda language, status=status: an_order(
                        status, language_code=language
                    ),
                    type_key,
                    {
                        "en": "It shows your order as it is today.",
                        "el": "Δείχνει την παραγγελία σας όπως είναι σήμερα.",
                    },
                )
                for status, type_key in (
                    (OrderStatus.DELIVERED, "order.delivered"),
                    (OrderStatus.COMPLETED, "order.completed"),
                    (OrderStatus.CANCELED, "order.canceled"),
                    (OrderStatus.RETURNED, "order.returned"),
                    (OrderStatus.REFUNDED, "order.status_refunded"),
                )
            ),
        ],
    )
    def test_the_email_says_so_in_the_orders_language(
        self, make, type_key, said, language
    ):
        order = make(language)
        press(order, type_key)

        [message] = mail.outbox
        assert said[language] in message.body
        assert said[language] in unescape(
            str(multipart_email(message).alternatives[0][0])
        )

    def test_a_first_send_does_not_say_so(self):
        order = a_shipped_order()
        send_shipping_notification_email.apply(args=[order.pk])

        [message] = mail.outbox
        assert "We are sending you this email again" not in (
            message.body + str(multipart_email(message).alternatives[0][0])
        )

    def test_a_refunds_email_is_of_the_same_refund(self):
        order = an_order(OrderStatus.RETURNED, PART_BACK, CARD)
        a_refund(order, "10.00")
        press(order, "order.refunded")

        [message] = mail.outbox
        assert "It is about the same refund, not a second one." in message.body
        assert "Amount refunded: €10.00" in message.body

    @pytest.mark.parametrize(
        ("type_key", "name", "content"),
        [
            ("order.receipt_issued", "INV-1.pdf", b"%PDF-issued"),
            ("order.credit_issued", "CRD-1.pdf", b"%PDF-credit"),
        ],
    )
    def test_a_document_is_the_one_already_issued(
        self, _pdf, type_key, name, content
    ):
        order = a_shipped_order()
        a_receipt(order)
        a_credit(order)
        press(order, type_key)

        [message] = mail.outbox
        assert (
            "The attached document is the one already issued, not a new one."
            in message.body
        )
        [attachment] = message.attachments
        assert (attachment.filename, attachment.content) == (name, content)
        _pdf.assert_not_called()

    def test_the_delivery_keeps_its_date_after_the_order_completed(self):
        order = an_order(
            OrderStatus.COMPLETED,
            metadata=quiet("COMPLETED"),
            status_updated_at=timezone.now(),
        )
        moved = OrderHistory.log_status_change(
            order, OrderStatus.SHIPPED, OrderStatus.DELIVERED
        )
        OrderHistory.objects.filter(pk=moved.pk).update(
            created_at=timezone.now() - timedelta(days=9)
        )
        moved.refresh_from_db()
        press(order, "order.delivered")

        day = formats.date_format(
            timezone.localtime(moved.created_at), "SHORT_DATETIME_FORMAT"
        )
        assert f"Date: {day}\n" in mail.outbox[0].body


@pytest.mark.django_db
class TestTheClaimIsTheGate:
    def test_two_presses_of_one_dialog(self):
        order = a_shipped_order()
        choice = choices(order)["order.shipped"]

        press(order, "order.shipped", choice)
        with pytest.raises(NotSentAgain, match="changed since you opened"):
            press(order, "order.shipped", choice)

        assert sent_to() == [ADDRESS]

    def test_a_press_before_the_first_has_left(self):
        """The task is queued and no worker took it yet: a dialog opened now
        is refused by the mark, not by what it shows."""
        order = a_shipped_order()
        press_with_no_worker(order, "order.shipped")

        with pytest.raises(NotSentAgain, match="already on its way out"):
            press(order, "order.shipped")

        assert len(lines(order)) == 1

    def test_a_new_dialog_after_it_was_sent_sends_one_more(self):
        order = a_shipped_order()
        for _time in range(2):
            press(order, "order.shipped")

        assert sent_to() == [ADDRESS, ADDRESS]

    @pytest.mark.parametrize("type_key", [RECEIVED, "order.shipped"])
    def test_the_events_own_task_stands_down(self, type_key):
        """The press took the claim: the task an event queues meanwhile does
        not send beside it."""
        order = a_shipped_order()
        run = press_with_no_worker(order, type_key)
        [due] = [
            each for each in offered_by(order) if each.type_key == type_key
        ]

        due.task.apply(args=due.args, task_id=OTHER)
        assert sent_to() == []

        run()
        assert sent_to() == [ADDRESS]

    def test_a_killed_worker_and_a_retry_send_one(self):
        order = a_shipped_order()
        run = press_with_no_worker(order, "order.shipped")

        with (
            patch(TRANSPORT, side_effect=SystemExit),
            pytest.raises(SystemExit),
        ):
            run()
        assert sent_to() == []
        run()
        run()

        assert sent_to() == [ADDRESS]
        assert "again" in mail.outbox[0].body.splitlines()[0]

    @pytest.mark.parametrize("sent_before", [False, True])
    def test_a_confirmation_that_fails_keeps_what_was_known(self, sent_before):
        """``confirmation_email_sent_at`` says that the order was announced,
        also when a later send fails."""
        stamp = {"confirmation_email_sent_at": "2026-12-01T10:00:00+00:00"}
        order = an_order(metadata=stamp if sent_before else {})
        run = press_with_no_worker(order, RECEIVED)
        [due] = offered_by(order)
        assert due.being_sent

        with patch(TRANSPORT, side_effect=OSError("relay down")):
            run(retries=3)

        assert Order.objects.get(pk=order.pk).metadata == (
            stamp if sent_before else {}
        )
        [due] = offered_by(order)
        assert (due.being_sent, due.last.status) == (False, Status.FAILED)

    def test_the_choice_is_only_of_what_is_due(self):
        order = an_order(OrderStatus.PROCESSING)
        forged = f"shipping_notification_email_sent:0:{ADDRESS}"

        with pytest.raises(NotSentAgain):
            send_again(order.pk, forged, by=STAFF)

        assert lines(order) == []

    def test_an_address_corrected_since_the_dialog_opened(self):
        order = a_shipped_order()
        choice = choices(order)["order.shipped"]
        Order.objects.filter(pk=order.pk).update(email=CORRECTED)

        with pytest.raises(NotSentAgain, match="changed since you opened"):
            send_again(order.pk, choice, by=STAFF)

        assert lines(order) == []


@pytest.mark.django_db(transaction=True)
def test_two_people_press_at_the_same_moment():
    """On two real connections: the second waits for the first's lock, then
    finds the email taken."""
    order = a_shipped_order()
    choice = choices(order)["order.shipped"]
    refused: list[str] = []
    failures: list[BaseException] = []

    def second() -> None:
        with translation.override("en"):
            try:
                send_again(order.pk, choice, by="other@example.com")
            except NotSentAgain as why:
                refused.append(str(why))

    with transaction.atomic():
        send_again(order.pk, choice, by=STAFF)
        worker = in_thread(second, failures)
        assert worker.blocked_within(10), failures
    worker.finish(10)

    assert failures == []
    assert len(refused) == 1
    assert sent_to() == [ADDRESS]


@pytest.mark.django_db
class TestAnAddressThatCannotBeWrittenTo:
    @pytest.mark.parametrize(
        ("change", "said"),
        [
            ({"email": ""}, "This order has no email address. Write it under"),
            (
                {"personal_data_erased_at": timezone.now()},
                "The customer's personal data has been erased",
            ),
        ],
    )
    def test_none_or_nobody(self, change, said):
        order = a_shipped_order()
        Order.objects.filter(pk=order.pk).update(**change)

        with pytest.raises(NotSentAgain, match=said):
            send_again(order.pk, choices(order)["order.shipped"], by=STAFF)

        assert lines(order) == []

    def test_one_that_takes_no_email_until_it_is_corrected(self):
        order = a_shipped_order()
        suppress(ADDRESS)

        with pytest.raises(NotSentAgain) as why:
            send_again(order.pk, choices(order)["order.shipped"], by=STAFF)

        assert str(why.value) == (
            f"The address {ADDRESS} does not take email: an earlier message "
            "to it came back, so nothing more is sent there. If it is wrong, "
            "correct it under “Customer Information”, save the order and try "
            "again. If it is right, the store's owner or an administrator "
            "takes it off the “Suppression list”, on the page “Emails”, and "
            "the email can be sent again. If it is refused once more, the "
            "email provider blocks it too: ask the platform's support."
        )
        assert lines(order) == []

        Order.objects.filter(pk=order.pk).update(email=CORRECTED)
        press(order, "order.shipped")
        assert sent_to() == [CORRECTED]

    def test_a_spam_complaint_stops_no_order_email(self):
        order = a_shipped_order()
        hold = suppress(ADDRESS)
        EmailSuppression.objects.filter(pk=hold.pk).update(
            scope=EmailSuppression.Scope.MARKETING
        )

        assert why_none(order, offered_by(order)) is None

    def test_an_automatic_email_it_stops_is_a_line_of_the_order(self):
        order = a_shipped_order()
        suppress(ADDRESS)
        send_shipping_notification_email.apply(args=[order.pk])

        [line] = lines(order)
        log = EmailLog.objects.get(status=Status.SKIPPED_SUPPRESSED)
        assert (line["to"], line["status"], line["log"]) == (
            ADDRESS,
            "skipped_suppressed",
            str(log.uuid),
        )
