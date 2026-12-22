from __future__ import annotations

from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

import pytest
import stripe
from django.utils import timezone
from extra_settings.models import Setting

from order.signals import order_refunded
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping.models import ShippingProvider
from shipping_boxnow.factories import BoxNowLockerFactory
from tests.utils.checkout_quote import _checkout
from tests.utils.mydata import LOADING, SELLER, FakeAade, mydata_enabled
from tests.utils.shipping import enable_rate
from tests.utils.stripe_refunds import (
    CREDENTIALS,
    CURRENT_REFUND_METADATA,
    CURRENT_REFUND_STATUS,
)


@pytest.fixture
def refunded_signals():
    """Every ``order_refunded`` the test caused, as its keyword arguments."""
    received: list[dict] = []

    def receiver(sender, **kwargs):
        received.append(kwargs)

    order_refunded.connect(receiver, weak=False)
    yield received
    order_refunded.disconnect(receiver)


@pytest.fixture
def refund_states():
    """Stripe's current state of each refund an event is built for
    (``tests.utils.stripe_refunds.refund_event``): the refund handlers read
    it with ``Refund.retrieve`` instead of trusting the event's snapshot.
    ``refund_states[refund_id] = "failed"`` changes what Stripe reports."""

    def retrieve(refund_id, **kwargs):
        if refund_id not in CURRENT_REFUND_STATUS:
            raise stripe.InvalidRequestError(
                f"No such refund: '{refund_id}'", "refund"
            )
        return SimpleNamespace(
            id=refund_id,
            status=CURRENT_REFUND_STATUS[refund_id],
            metadata=CURRENT_REFUND_METADATA.get(refund_id, {}),
        )

    CURRENT_REFUND_STATUS.clear()
    CURRENT_REFUND_METADATA.clear()
    with (
        mock.patch(
            "tenant.credentials.stripe_credentials", return_value=CREDENTIALS
        ),
        mock.patch(
            "order.payments.stripe_provider.stripe.Refund.retrieve",
            side_effect=retrieve,
        ),
    ):
        yield CURRENT_REFUND_STATUS
    CURRENT_REFUND_STATUS.clear()
    CURRENT_REFUND_METADATA.clear()


@pytest.fixture
def locker_checkout():
    """A cart, a BOX NOW rate and locker 4 in its country, and the pay way
    a locker takes."""
    with patch(
        "shipping_boxnow.services.common.is_configured", return_value=True
    ):
        ShippingProvider.objects.filter(code="boxnow").update(is_active=True)
        checkout = _checkout()
        enable_rate(
            checkout.country, provider_code="boxnow", kind="pickup_point"
        )
        checkout.pay_way = PayWayFactory(
            provider_code="boxnow_pay_on_the_go",
            settlement=PaySettlement.CARRIER_TERMINAL,
            active=True,
        )
        checkout.locker = BoxNowLockerFactory(
            external_id="4",
            address_line_1="Ermou 12",
            address_line_2="Athens",
            postal_code="105 63",
            country_code=checkout.country.alpha_2,
        )
        yield checkout


@pytest.fixture
def returns_in_force(db, settings):
    """The duty of the return receipt (#1103) started before today, whatever
    day the suite runs, in a store with its dispatch point set."""
    settings.MYDATA_RETURN_RECEIPTS_FROM = timezone.localdate()
    for name, value in (LOADING | SELLER).items():
        Setting.objects.update_or_create(
            name=name,
            defaults={"value_type": "string", "value_string": value},
        )
    with patch(
        "order.accounting.receipt_render.render_pdf_bytes",
        return_value=b"%PDF-1.4 test",
    ):
        yield


@pytest.fixture
def no_weasyprint():
    """For tests where the PDF's bytes are not under test."""
    with patch(
        "order.accounting.receipt_render.render_pdf_bytes",
        return_value=b"%PDF-1.4 test",
    ):
        yield


@pytest.fixture
def dispatch_point():
    """The store's dispatch point and its seller's details, written as its
    setting rows."""
    for name, value in (LOADING | SELLER).items():
        Setting.objects.update_or_create(
            name=name,
            defaults={"value_type": "string", "value_string": value},
        )


@pytest.fixture
def receipt_render_and_site(settings):
    """The platform's addresses a receipt and its emails print, with the
    PDF render stubbed."""
    settings.SITE_NAME = "GrooveShop"
    settings.INFO_EMAIL = "support@example.com"
    settings.NUXT_BASE_URL = "http://example.com"
    settings.STATIC_BASE_URL = "http://example.com"
    settings.DEFAULT_FROM_EMAIL = "no-reply@example.com"
    with patch(
        "order.accounting.receipt_render.render_pdf_bytes",
        return_value=b"%PDF-1.4 test",
    ):
        yield


@pytest.fixture
def aade():
    """A store the platform issues for, and the AADE it sends to."""
    with mydata_enabled(), FakeAade() as fake:
        yield fake


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    """Run a block and then what it left for after the commit."""
    return lambda: django_capture_on_commit_callbacks(execute=True)
