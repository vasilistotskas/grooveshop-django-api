"""Multipart HTML rendering for django-allauth account emails.

Every allauth mail is an email type (``user.emails.ALLAUTH_TYPES``) with an
HTML and a text template under ``core/templates/emails/``, rendered through
the shared theme context, so each attaches as the ``text/html`` alternative
of the outbound multipart message.
"""

from __future__ import annotations

import pytest
from allauth.core.context import request_context
from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.test import RequestFactory

from tests.utils.mail import multipart_email
from user.adapter import UserAccountAdapter
from user.factories.account import UserAccountFactory


@pytest.mark.django_db
class TestAccountEmailMultipartRendering:
    def test_login_code_email_attaches_themed_html_alternative(self):
        user = UserAccountFactory()
        request = RequestFactory().get("/")
        # Templates render through core's context processors (metadata),
        # which read request.user — RequestFactory skips
        # AuthenticationMiddleware, so it's never set by default.
        request.user = AnonymousUser()

        mail.outbox = []
        with request_context(request):
            UserAccountAdapter(request).send_mail(
                "account/email/login_code",
                user.email,
                {"user": user, "code": "123456"},
            )

        assert len(mail.outbox) == 1
        msg = multipart_email(mail.outbox[0])

        assert len(msg.alternatives) == 1, (
            "expected exactly one text/html alternative attached"
        )
        html_body, mimetype = msg.alternatives[0]
        assert mimetype == "text/html"
        assert "123456" in html_body
        # Rendered through the shared base — not a bare unbranded body.
        assert "email-wrapper" in html_body
