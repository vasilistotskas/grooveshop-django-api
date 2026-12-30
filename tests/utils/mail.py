"""A multipart email read in a test."""

from __future__ import annotations

from django.core.mail import EmailMessage, EmailMultiAlternatives


def multipart_email(message: EmailMessage) -> EmailMultiAlternatives:
    """*message* as ``EmailMultiAlternatives``: fails when the mail has no
    alternatives."""
    assert isinstance(message, EmailMultiAlternatives), type(message)
    return message
