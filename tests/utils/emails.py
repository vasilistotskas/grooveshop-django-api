"""Test-only email types, and a catalogue to register them in.

Production registers nothing until the send sites move onto the pipeline,
so the registry, the gates and the pipeline are tested over probe types
that live here, never in production code. The ``catalogue`` fixture swaps
the registry's contents for the test and puts them back after, and makes
the probe templates (``tests/templates/emails_test/``) loadable.
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.db import connection

from emails.gates import CarrierGate, FeatureGate, ScheduleGate, StoreSwitchGate
from emails.recipients import Recipient
from emails.registry import registry
from emails.types import Audience, EmailType, Kind, MarketingBasis

TEMPLATE_ROOT = Path(__file__).resolve().parent.parent / "templates"
PROBE_TEMPLATES = "emails_test/probe"

#: An existing msgid with a Greek translation, so a render in ``el`` proves
#: the subject is translated under the recipient's language.
TRANSLATED_SUBJECT = "Your Order #{order_id} Has Shipped"


def resend_answered(status: int) -> requests.HTTPError:
    """What the Resend transport raises for an answer of *status*."""
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"Resend answered {status}", response=response)


def probe_object(**overrides) -> SimpleNamespace:
    """What the probe types are about: a marker the body prints, an id the
    subject prints, and the customer."""
    return SimpleNamespace(
        **{
            "marker": "MARKER",
            "order_id": 7,
            "email": "customer@example.test",
            "language": "en",
            **overrides,
        }
    )


def probe(key: str = "probe.notice", **overrides) -> EmailType:
    fields = {
        "key": key,
        "title": "Probe",
        "description": "A probe type.",
        "area": "probes",
        "audience": Audience.CUSTOMER,
        "kind": Kind.TRANSACTIONAL,
        "templates": PROBE_TEMPLATES,
        "subject": TRANSLATED_SUBJECT,
        "build_context": lambda obj, env: {
            "marker": obj.marker,
            "order_id": obj.order_id,
        },
        "sample": lambda env: probe_object(),
        "recipients": lambda obj: [Recipient(obj.email, obj.language)],
        **overrides,
    }
    if fields["kind"] is Kind.MARKETING:
        fields.setdefault("basis", MarketingBasis.CONSENT)
    return EmailType(**fields)


def add_template_root(settings, root: Path) -> None:
    """Make *root* a template directory. Assigned whole: the template
    engines are rebuilt when the setting is replaced, not when it is
    edited in place."""
    templates = copy.deepcopy(settings.TEMPLATES)
    templates[0]["DIRS"] = [*templates[0]["DIRS"], str(root)]
    settings.TEMPLATES = templates


@pytest.fixture
def probe_templates(settings) -> None:
    """The probe templates, loadable beside the project's own."""
    add_template_root(settings, TEMPLATE_ROOT)


@pytest.fixture
def catalogue(
    monkeypatch, probe_templates
) -> Callable[..., tuple[EmailType, ...]]:
    """``catalogue(*types)`` registers *types* in an empty registry and
    freezes it; the registry's own contents return after the test."""
    monkeypatch.setattr(registry, "_types", {})
    monkeypatch.setattr(registry, "_frozen", False)

    def register(*types: EmailType) -> tuple[EmailType, ...]:
        for email_type in types:
            registry.register(email_type)
        registry.freeze()
        return types

    return register


@pytest.fixture
def open_email_gates():
    """Every gate of every email type open, for a test about what an email
    says or where it goes rather than whether the store sends it."""
    with (
        patch.object(FeatureGate, "is_open", return_value=True),
        patch.object(StoreSwitchGate, "is_open", return_value=True),
        patch.object(CarrierGate, "is_open", return_value=True),
        patch.object(ScheduleGate, "is_open", return_value=True),
    ):
        yield


class HeldTransport:
    """The SMTP send, held at its start until ``release`` is set, for tests
    that run two sends on two connections (``tests.utils.concurrency``).

    ``calls`` holds the backend pid of each send's session, so a test can
    end the session of a send that is held, as a worker that dies would.
    """

    def __init__(self, wait: float) -> None:
        self.calls: list[int] = []
        self.sending = threading.Event()
        self.release = threading.Event()
        self.wait = wait
        self.real = mail.EmailMultiAlternatives.send

    def patched(self):
        """The send as the class attribute it replaces: a function, which
        the message binds to as ``self``."""

        def send(message, *args, **kwargs):
            return self.send(message, *args, **kwargs)

        return patch("emails.transport.EmailMultiAlternatives.send", send)

    def send(self, message, *args, **kwargs):
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            (pid,) = cursor.fetchone()
        self.calls.append(pid)
        self.sending.set()
        assert self.release.wait(self.wait)
        return self.real(message, *args, **kwargs)


def fails_for(address: str, error: Exception, *, times: int):
    """Sending to *address* raises *error* the first *times* times; every
    other message is sent."""
    send = EmailMultiAlternatives.send
    left = [times]

    def fail(message, fail_silently=False):
        if message.to == [address] and left[0] > 0:
            left[0] -= 1
            raise error
        return send(message, fail_silently)

    return patch.object(
        EmailMultiAlternatives, "send", autospec=True, side_effect=fail
    )
