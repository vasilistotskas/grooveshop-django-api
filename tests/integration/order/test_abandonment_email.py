"""Regression test: the abandoned-cart email's unsubscribe link must use the
current signing-based token scheme.

send_checkout_abandonment_emails once hand-rolled an old uidb64 format,
producing links that always failed BadSignature. Its List-Unsubscribe header
now carries the pipeline's signed token.
"""

from __future__ import annotations

import re

from django.core import mail
from django.test import TestCase, override_settings

from cart.factories.cart import CartFactory
from emails import optout
from order.tasks.periodic import send_checkout_abandonment_emails
from tests.utils.checkout_reminders import (
    left_checkout,
    set_reminder_hours,
    subscribed_to_newsletter,
)
from user.factories.account import UserAccountFactory


@override_settings(
    API_BASE_URL="https://api.test-site.com",
    DEFAULT_FROM_EMAIL="no-reply@test.com",
    INFO_EMAIL="info@test.com",
    SITE_NAME="GrooveShop",
)
class AbandonmentEmailUnsubscribeTestCase(TestCase):
    def test_unsubscribe_link_is_a_valid_signing_token(self):
        user = UserAccountFactory(email="shopper@example.com", num_addresses=0)
        subscribed_to_newsletter(user)
        set_reminder_hours(2)
        left_checkout(CartFactory(user=user, num_cart_items=0))

        mail.outbox = []
        sent = send_checkout_abandonment_emails()

        self.assertEqual(sent, 1)
        self.assertEqual(len(mail.outbox), 1)

        # RFC 8058 one-click: the header names this address and this type
        # under the pipeline's signed token (schema-scoped), not the dead
        # uidb64/reset-token format.
        header = mail.outbox[0].extra_headers["List-Unsubscribe"]
        match = re.search(r"<(https://[^>]+)>", header)
        self.assertIsNotNone(match)
        url = match.group(1)
        self.assertIn("/api/v1/emails/unsubscribe/", url)
        claims = optout.read_token(url.rstrip("/").rsplit("/", 1)[1])
        self.assertEqual(claims.address_hash, optout.address_hash(user.email))
        self.assertEqual(claims.type_key, "cart.checkout_abandoned")
