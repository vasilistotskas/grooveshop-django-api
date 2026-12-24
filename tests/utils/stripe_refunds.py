"""Stripe's refund endpoint, for tests that refund a payment.

``stripe.Refund.create`` is the one seam that is patched: the provider
builds its real request and reads a real-shaped refund back, so an
assertion on :attr:`FakeStripeRefunds.calls` inspects what would have gone
to Stripe. Idempotency follows Stripe's documented behaviour
(docs.stripe.com/api/idempotent_requests): the first answer for a key is
kept and returned for a repeat of the same request, and reusing a key with
different parameters is an ``IdempotencyError``.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, Self
from unittest import mock

import stripe
from djstripe.models import Event

CREDENTIALS = {
    "secret_key": "sk_test_ledger",
    "publishable_key": "pk_test_ledger",
    "live_mode": False,
}


class FakeStripeRefunds:
    """A Stripe that refunds payment intents.

    ``status`` is what a new refund reports (``succeeded``, ``pending``,
    ``requires_action``, ``failed``, ``canceled``); ``fail_with`` makes the
    next calls raise that error instead.
    """

    def __init__(
        self,
        *,
        status: str = "succeeded",
        fail_with: Exception | None = None,
        lose_answer: bool = False,
        list_fails_with: Exception | None = None,
        id_prefix: str = "re",
    ):
        self.status = status
        self.fail_with = fail_with
        #: Make the refund, then drop the connection before answering.
        self.lose_answer = lose_answer
        self.list_fails_with = list_fails_with
        self.id_prefix = id_prefix
        #: Every call, as the keyword arguments Stripe received.
        self.calls: list[dict[str, Any]] = []
        #: The refunds Stripe actually made (a replayed key makes none).
        self.created: list[SimpleNamespace] = []
        #: Every list-refunds call, as the keyword arguments Stripe received.
        self.list_calls: list[dict[str, Any]] = []
        self._by_key: dict[str, tuple[dict[str, Any], SimpleNamespace]] = {}
        self._patches = [
            mock.patch(
                "tenant.credentials.stripe_credentials",
                return_value=CREDENTIALS,
            ),
            mock.patch(
                "order.payments.stripe_provider.stripe.Refund.create",
                side_effect=self._create,
            ),
            mock.patch(
                "order.payments.stripe_provider.stripe.Refund.list",
                side_effect=self._list,
            ),
            mock.patch(
                "order.payments.stripe_provider.stripe.Refund.retrieve",
                side_effect=self._retrieve,
            ),
            mock.patch(
                "order.payments.stripe_provider.Refund.sync_from_stripe_data"
            ),
        ]

    def __enter__(self) -> Self:
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *exc_info) -> None:
        for patch in reversed(self._patches):
            patch.stop()

    def _create(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        if self.fail_with is not None:
            raise self.fail_with
        key = kwargs.get("idempotency_key")
        params = {
            name: value
            for name, value in kwargs.items()
            if name not in {"idempotency_key", "api_key"}
        }
        if key in self._by_key:
            saved_params, refund = self._by_key[key]
            if saved_params != params:
                raise stripe.IdempotencyError(
                    "Keys for idempotent requests can only be used with the "
                    "same parameters they were first used with."
                )
            return refund
        refund = SimpleNamespace(
            id=f"{self.id_prefix}_{len(self.created) + 1}",
            status=self.status,
            amount=params["amount"],
            currency="eur",
            payment_intent=params["payment_intent"],
            metadata=params.get("metadata"),
            created=int(time.time()),
        )
        self.created.append(refund)
        if key is not None:
            self._by_key[key] = (params, refund)
        if self.lose_answer:
            raise stripe.APIConnectionError("the answer was lost")
        return refund

    def _list(self, **kwargs: Any) -> SimpleNamespace:
        """``stripe.Refund.list``: the refunds of one payment intent."""
        self.list_calls.append(kwargs)
        if self.list_fails_with is not None:
            raise self.list_fails_with
        refunds = [
            r
            for r in self.created
            if r.payment_intent == kwargs["payment_intent"]
        ]
        return SimpleNamespace(auto_paging_iter=lambda: iter(refunds))

    def _retrieve(self, refund_id: str, **kwargs: Any) -> SimpleNamespace:
        """``stripe.Refund.retrieve``: a refund by id, or Stripe's
        "no such refund"."""
        for refund in self.created:
            if refund.id == refund_id:
                return refund
        raise stripe.InvalidRequestError(
            f"No such refund: '{refund_id}'", "refund"
        )

    def refunded(
        self, payment_intent: str, cents: int, *, status: str = "succeeded"
    ) -> SimpleNamespace:
        """A refund of *payment_intent* made in the dashboard: no call of
        ours, but Stripe lists and retrieves it."""
        refund = SimpleNamespace(
            id=f"{self.id_prefix}_{len(self.created) + 1}",
            status=status,
            amount=cents,
            currency="eur",
            payment_intent=payment_intent,
            metadata=None,
            created=int(time.time()),
        )
        self.created.append(refund)
        return refund

    @property
    def keys(self) -> list[str]:
        """The idempotency key of every call, in order."""
        return [call["idempotency_key"] for call in self.calls]

    @property
    def amounts(self) -> list[int]:
        """The minor-unit amount of every call, in order."""
        return [call["amount"] for call in self.calls]


#: What Stripe says each refund IS NOW, by refund id, for the
#: ``refund_states`` fixture (``tests/integration/order/conftest.py``). An
#: event is a snapshot of a moment earlier; the handlers read this instead.
CURRENT_REFUND_STATUS: dict[str, str] = {}
#: The metadata Stripe holds on each refund (the attempt key, for a refund
#: this app made).
CURRENT_REFUND_METADATA: dict[str, dict[str, str]] = {}


def refund_event(
    refund_id: str,
    payment_intent: str,
    cents: int,
    *,
    status: str = "succeeded",
    current: str | None = None,
    metadata: dict[str, str] | None = None,
    currency: str = "eur",
    event_type: str = "refund.created",
    event_id: str | None = None,
) -> mock.Mock:
    """The ``refund.created`` (or ``refund.updated``) event Stripe sends for
    a refund: ``data.object`` is the Refund (docs.stripe.com/api/events/types).
    *status* is the snapshot the event carries; *current* what Stripe holds
    by the time the handler asks (default: the same).
    """

    CURRENT_REFUND_STATUS[refund_id] = current or status
    CURRENT_REFUND_METADATA[refund_id] = metadata or {}

    event = mock.Mock(spec=Event)
    event.id = event_id or f"evt_{refund_id}"
    event.type = event_type
    event.data = {
        "object": {
            "id": refund_id,
            "object": "refund",
            "payment_intent": payment_intent,
            "amount": cents,
            "currency": currency,
            "status": status,
        }
    }
    return event
