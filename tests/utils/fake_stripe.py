"""An in-memory Stripe for tests that need an intent to carry its metadata.

``StripePaymentProvider`` is exercised for real: ``create`` stores whatever
the provider sends (amount, currency, metadata), ``retrieve`` hands it back,
so what an intent was created FOR travels exactly as it does against
Stripe. Only the network edge (``stripe.PaymentIntent``), the dj-stripe sync
and the tenant credential read are replaced.
"""

from __future__ import annotations

from contextlib import contextmanager
from itertools import count
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch


class FakeStripe:
    def __init__(self) -> None:
        self.intents: dict[str, SimpleNamespace] = {}
        self._ids = count(1)

    def create(self, **params: Any) -> SimpleNamespace:
        intent_id = f"pi_fake_{next(self._ids)}"
        intent = SimpleNamespace(
            id=intent_id,
            status="requires_payment_method",
            client_secret=f"{intent_id}_secret",
            next_action=None,
            amount=params["amount"],
            amount_received=0,
            currency=params["currency"],
            metadata=dict(params.get("metadata") or {}),
            created=1_700_000_000,
        )
        self.intents[intent_id] = intent
        return intent

    def retrieve(self, intent_id: str, **_: Any) -> SimpleNamespace:
        return self.intents[intent_id]

    def pay(self, intent_id: str) -> SimpleNamespace:
        """The shopper confirms the intent and Stripe collects it."""
        intent = self.intents[intent_id]
        intent.status = "succeeded"
        intent.amount_received = intent.amount
        return intent


@contextmanager
def fake_stripe():
    stripe = FakeStripe()
    with (
        patch(
            "order.payments.stripe_provider.stripe.PaymentIntent.create",
            stripe.create,
        ),
        patch(
            "order.payments.stripe_provider.stripe.PaymentIntent.retrieve",
            stripe.retrieve,
        ),
        patch(
            "order.payments.stripe_provider.PaymentIntent.sync_from_stripe_data"
        ),
        patch(
            "tenant.credentials.stripe_credentials",
            return_value={
                "secret_key": "sk_test_dummy_tenant_key",
                "publishable_key": "pk_test_dummy_tenant_key",
                "live_mode": False,
            },
        ),
    ):
        yield stripe


class FakeStripeClient:
    """``stripe.StripeClient`` over one session and one intent. Expiring
    or canceling changes them, or answers with *refusal*."""

    def __init__(self, *, session="", unpaid=True, intent="", refusal=None):
        self.session = session
        self.unpaid = unpaid
        self.intent = intent
        self.refusal = refusal
        self.ended: list[str] = []
        self.v1 = SimpleNamespace(
            checkout=SimpleNamespace(
                sessions=SimpleNamespace(
                    retrieve=self._session, expire=self._expire
                )
            ),
            payment_intents=SimpleNamespace(
                retrieve=self._intent, cancel=self._cancel
            ),
        )

    def _session(self, _reference, params):
        assert params == {"expand": ["payment_intent"]}
        return SimpleNamespace(
            status=self.session,
            payment_status="unpaid" if self.unpaid else "paid",
            payment_intent=SimpleNamespace(status=self.intent),
        )

    def _intent(self, _reference):
        return SimpleNamespace(status=self.intent)

    def _expire(self, reference):
        self.ended.append(reference)
        if self.refusal is not None:
            raise self.refusal
        self.session = "expired"

    def _cancel(self, reference, params):
        self.ended.append(reference)
        if self.refusal is not None:
            raise self.refusal
        self.intent = "canceled"
