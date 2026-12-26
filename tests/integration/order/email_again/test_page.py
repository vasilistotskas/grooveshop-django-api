"""The dialog of "Send an email again" and the order's history, on the order's
page."""

from __future__ import annotations

import re
from html import unescape
from unittest.mock import patch

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import formats, timezone, translation

from emails.models import EmailLog
from emails.status import Status
from order.admin.order import OrderAdmin
from order.communications.email_claim import NOTE_OF_EMAIL
from order.enum.status import OrderStatus
from order.models import Order, OrderHistory
from order.privacy import erase_orders
from order.tasks.shipping_email import send_shipping_notification_email
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.integration.order.email_again.support import (
    ADDRESS,
    CARD,
    CORRECTED,
    STAFF,
    TRANSPORT,
    UNPAID,
    a_receipt,
    a_shipped_order,
    an_order,
    choices,
    hours_later,
    lines,
    press,
    press_with_no_worker,
    sent_to,
)
from user.factories import UserAccountFactory


@pytest.fixture
def client(db):
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True, email=STAFF),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )
    return client


def _url(order):
    return reverse("admin:order_order_send_email_again", args=[order.pk])


def _text(page):
    shown = re.sub(r"<[^>]+>", " ", page.content.decode())
    return " ".join(unescape(shown).split())


@pytest.mark.django_db
class TestThePage:
    def test_the_order_offers_it(self, client):
        order = a_shipped_order()
        page = client.get(reverse("admin:order_order_change", args=[order.pk]))

        assert _url(order) in [
            each.get("path") for each in page.context["actions_detail"]
        ]

    def test_who_may_not_change_orders_does_not(self, client):
        order = a_shipped_order()
        choice = choices(order)["order.shipped"]
        with patch.object(
            OrderAdmin, "has_change_permission", return_value=False
        ):
            opened = client.get(_url(order))
            answered = client.post(
                _url(order), {"_form_submitted": "on", "email": choice}
            )

        assert (opened.status_code, answered.status_code) == (403, 403)
        assert lines(order) == []

    @pytest.mark.parametrize(
        ("status", "words"),
        [
            (Status.SENT, "."),
            (Status.DELIVERED, ", and delivered."),
            (Status.BOUNCED, ", and came back: it did not arrive."),
        ],
    )
    def test_the_dialog_says_how_each_went(self, client, status, words):
        order = a_shipped_order()
        send_shipping_notification_email.apply(args=[order.pk])
        EmailLog.objects.update(status=status)
        Order.objects.filter(pk=order.pk).update(email=CORRECTED)
        [line] = OrderHistory.objects.filter(
            order=order, new_value__has_key=NOTE_OF_EMAIL
        )
        when = formats.date_format(
            timezone.localtime(line.created_at), "SHORT_DATETIME_FORMAT"
        )
        shown = _text(client.get(_url(order)))

        assert (
            f"It goes to the order's address as it is now: {CORRECTED}" in shown
        )
        assert (
            "Order received Not sent yet. "
            f"Order shipped Sent on {when} to {ADDRESS}{words}"
        ) in shown

    def test_one_sent_before_the_order_kept_a_record(self, client):
        order = a_shipped_order(
            metadata={"shipping_notification_email_sent": True},
        )

        assert (
            "It was sent earlier, or your store had it turned off then: there "
            "is no record here of when and where to."
        ) in _text(client.get(_url(order)))

    def test_an_answer_sends_and_says_where_to(self, client):
        order = a_shipped_order()
        choice = choices(order)["order.shipped"]
        answer = client.post(
            _url(order), {"_form_submitted": "on", "email": choice}
        )

        assert answer.headers["HX-Redirect"] == reverse(
            "admin:order_order_change", args=[order.pk]
        )
        assert [str(m) for m in get_messages(answer.wsgi_request)] == [
            (
                f"“Order shipped” is on its way to {ADDRESS}. Open “Send an "
                "email again” in a while to see how it went."
            )
        ]
        assert sent_to() == [ADDRESS]
        assert LogEntry.objects.get().change_message == (
            "Asked for the email order.shipped again"
        )

    def test_an_answer_to_an_old_dialog_shows_the_emails_as_they_are(
        self, client
    ):
        order = a_shipped_order()
        choice = choices(order)["order.shipped"]
        send_shipping_notification_email.apply(args=[order.pk])
        mail.outbox.clear()

        answer = client.post(
            _url(order), {"_form_submitted": "on", "email": choice}
        )

        shown = _text(answer)
        assert "HX-Redirect" not in answer.headers
        assert "Nothing was sent: this changed since you opened it." in shown
        assert "Order shipped Sent on " in shown
        assert sent_to() == []

    def test_an_email_on_its_way_is_not_sent_beside(self, client):
        order = a_shipped_order()
        press_with_no_worker(order, "order.shipped")
        assert "Order shipped On its way out now." in _text(
            client.get(_url(order))
        )

        answer = client.post(
            _url(order),
            {
                "_form_submitted": "on",
                "email": choices(order)["order.shipped"],
            },
        )

        assert [str(m) for m in get_messages(answer.wsgi_request)] == [
            "Nothing was sent: this email is already on its way out."
        ]

    @pytest.mark.parametrize(
        ("make", "said"),
        [
            (
                lambda: an_order(
                    OrderStatus.PENDING, UNPAID, CARD, confirmed_at=None
                ),
                "This order has no email to send again as it is now.",
            ),
            (
                lambda: a_shipped_order(email=""),
                "This order has no email address.",
            ),
        ],
    )
    def test_with_nothing_to_send_it_says_why(self, client, make, said):
        page = client.get(_url(make()))

        assert said in _text(page)
        assert "Send again" not in _text(page)

    def test_one_whose_task_is_gone_did_not_go_out(self, client):
        order = a_shipped_order()
        press_with_no_worker(order, "order.shipped")

        with hours_later(1):
            shown = _text(client.get(_url(order)))

        assert ("Order shipped There is no record that it went out.") in shown

    @pytest.mark.parametrize(
        ("language", "asked", "ended"),
        [
            (
                "en",
                (
                    "{by} asked for the email “Receipt issued: INV-1” to be sent "
                    "again, to {to}."
                ),
                "“Receipt issued: INV-1”: Sent on {when} to {to}.",
            ),
            (
                "el",
                (
                    "Ο χρήστης {by} ζήτησε να σταλεί ξανά το email «Εκδόθηκε "
                    "απόδειξη: INV-1», στη διεύθυνση {to}."
                ),
                (
                    "«Εκδόθηκε απόδειξη: INV-1»: Στάλθηκε στις {when} στη "
                    "διεύθυνση {to}."
                ),
            ),
        ],
    )
    def test_the_history_reads_in_the_pages_language(
        self, client, language, asked, ended
    ):
        order = a_shipped_order()
        a_receipt(order)
        press(order, "order.receipt_issued")
        OrderHistory.log_note(order, "Written before emails had notes")
        sent = OrderHistory.objects.get(
            order=order, new_value__status=Status.SENT
        )
        with translation.override(language):
            url = reverse("admin:order_order_change", args=[order.pk])
            when = formats.date_format(
                timezone.localtime(sent.created_at), "SHORT_DATETIME_FORMAT"
            )
            page = _text(client.get(url, headers={"accept-language": language}))

        for line in (asked, ended):
            assert line.format(by=STAFF, to=ADDRESS, when=when) in page
        assert "Written before emails had notes" in page

    def test_an_erased_orders_page_still_reads_its_email_lines(self, client):
        """The customer's reason for canceling is the code of how the send
        ended."""
        order = a_shipped_order(metadata={"cancellation": {"reason": "failed"}})
        with patch(TRANSPORT, side_effect=OSError("relay down")):
            send_shipping_notification_email.apply(args=[order.pk], retries=3)

        erase_orders([order.pk], placeholder_email="deleted@deleted.invalid")

        [line] = lines(order)
        assert (line["status"], line["to"]) == ("failed", "[deleted]")
        assert ADDRESS not in line["note"]
        page = client.get(reverse("admin:order_order_change", args=[order.pk]))
        assert page.status_code == 200
        assert "“Order shipped”: Could not be sent on " in _text(page)
