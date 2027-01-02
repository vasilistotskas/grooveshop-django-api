"""Starting a payment for an order: who may be charged, and how a hosted
checkout session opens (#578).

``OrderViewSet.create_checkout_session`` validates the request body and
answers what this module raises; the rules, the provider calls and the
locking are here.

No transaction spans a provider call (``ATOMIC_REQUESTS`` is off and a
call to the provider can take seconds): ``PaymentStartService`` methods are
never wrapped in ``transaction.atomic``. The order is read unlocked before
the provider is called (``OpenPayment.of``); one short transaction
afterwards locks that row alone and writes the session only if nothing the
read saw has changed (``OpenPayment.lock_unchanged``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from django.db import transaction
from djmoney.money import Money

from order.enum.payment_start import PaymentRefusal
from order.enum.status import OrderStatus
from order.exceptions import (
    CheckoutSessionFailedError,
    OrderChangedDuringPaymentError,
    OrderNotPayableError,
    PaymentInProgressError,
    PaymentMethodNotOnlineError,
    PaymentStatusUnavailableError,
    PaymentWindowExpiredError,
    PayWayUnavailableError,
)
from order.models.order import PAYMENT_SUBMITTED_KEY, Order
from order.payments import payment_hold
from order.payments.payment import get_payment_provider, provider_supports
from order.payments.payment_binding import PaymentPurpose
from order.payments.provider import (
    LiveCheckoutSession,
    OpenPayment,
    PaymentProvider,
)
from pay_way.services import PayWayService

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HostedCheckout:
    """A hosted payment session the client sends the buyer to.

    ``status`` is ``"open"`` for a session that was already live and is
    returned again, and the provider's own word (``"created"``) for one
    this request opened.
    """

    session_id: str
    checkout_url: str
    status: str
    amount: Money
    provider: str
    expires_at: datetime


class PaymentStartService:
    @staticmethod
    def refusal(order: Order) -> PaymentRefusal | None:
        """Why a payment cannot be started for *order*, or ``None``.

        Only an unpaid order still waiting for its payment may be
        charged. A canceled order carries a CANCELED payment too
        (``Order.settle_unpaid_payment``) and has released its stock;
        charging it would take money for goods that will never ship.

        Not ``payment_hold.awaiting_payment`` (PENDING plus an online
        payment that is not final) and not ``checkout.resume._still_payable``
        (which keeps an order with a live link past the window): each
        answers a different question. The order of the checks is part of
        the rule: a paid order past its window is "already paid".
        """
        if order.is_paid:
            return PaymentRefusal.ALREADY_PAID
        if order.status != OrderStatus.PENDING:
            return PaymentRefusal.NOT_OPEN
        if payment_hold.window_closed(order):
            return PaymentRefusal.WINDOW_EXPIRED
        return None

    @classmethod
    def hosted_checkout_provider(cls, order: Order) -> PaymentProvider:
        """The provider that opens a hosted checkout for *order*, once the
        gates pass, in this order: :meth:`refusal`, the pay way's
        provider can host a checkout, the store holds its credentials.

        Raises :class:`OrderNotPayableError`,
        :class:`PaymentMethodNotOnlineError` and
        :class:`PayWayUnavailableError`. It runs before the request body is
        read, so an order that cannot be paid answers its refusal, not the
        400 of a bad body.
        """
        if (refusal := cls.refusal(order)) is not None:
            raise OrderNotPayableError(refusal)

        if not order.pay_way or not provider_supports(
            order.pay_way.provider_code, "supports_hosted_checkout"
        ):
            logger.info(
                "Checkout session refused: order=%s pay_way=%s "
                "provider=%s does not support a hosted checkout session",
                order.id,
                order.pay_way_id,
                getattr(order.pay_way, "provider_code", None),
            )
            raise PaymentMethodNotOnlineError

        # The shopper-facing pay-way list already hides unconfigured
        # providers, but a stale client (or a key removed mid-session)
        # could still submit one: refuse before the provider constructor
        # raises ImproperlyConfigured.
        if not PayWayService.is_provider_configured(
            order.pay_way.provider_code
        ):
            raise PayWayUnavailableError(order.pay_way_id)

        return get_payment_provider(order.pay_way.provider_code)

    @classmethod
    def open_hosted_checkout(
        cls,
        order: Order,
        provider: PaymentProvider,
        *,
        success_url: str,
        cancel_url: str,
        customer_email: str,
        description: str,
        subscriber_id: int | None,
    ) -> HostedCheckout:
        """The hosted session the buyer pays *order* through.

        Asking for a link is idempotent (#643): while one is payable it
        is the answer, and a paid one whose webhook has not landed is
        never followed by a second link. The provider is read with no row
        locked; a link is never minted blind. A live session is the
        answer, whatever is left of the window; only a new one needs the
        provider's minimum lifetime. A request that opens a session or
        reuses one closes an open client-confirmed intent first (the two
        are never payable together), and a refused request closes nothing.

        Raises :class:`PaymentWindowExpiredError`,
        :class:`PaymentInProgressError`,
        :class:`PaymentStatusUnavailableError`,
        :class:`CheckoutSessionFailedError` and
        :class:`OrderChangedDuringPaymentError`.

        Never call it inside a transaction, and never decorate it with
        one: the provider calls would hold a connection and a lock.
        """
        observed = OpenPayment.of(order, provider)
        live = provider.live_checkout_session(order)
        if live is None and payment_hold.window_closed(
            order, provider.min_hosted_session
        ):
            # A hosted link the provider cannot open for what is left of
            # the window is refused, never stretched past it.
            raise PaymentWindowExpiredError
        if not cls._close_open_intent(order, provider):
            raise PaymentInProgressError(
                f"the open payment of order {order.id} may still land"
            )
        if live is not None:
            return cls._reused(order, provider, live)

        params = {
            "success_url": success_url,
            "cancel_url": cancel_url,
            "customer_email": customer_email,
            "description": description,
        }
        if subscriber_id is not None:
            params["subscriber_id"] = subscriber_id
        # Provider-specific extras come from the provider, not from a
        # branch here that every future PSP would have to find.
        params.update(provider.checkout_session_params(order))

        # Charge what the customer actually owes: line items and extras
        # minus any loyalty redemption, never the undiscounted total.
        # Stripe also receives shipping_price separately for a proper
        # line-item breakdown on the checkout page.
        amount = order.calculate_order_total_amount()
        success, checkout_response = provider.create_checkout_session(
            amount=amount,
            order_id=str(order.id),
            order_uuid=str(order.uuid),
            purpose=PaymentPurpose.ORDER,
            subject=str(order.uuid),
            # The link stops being payable when the stock hold ends.
            expires_at=payment_hold.deadline(order),
            **params,
        )
        if not success:
            raise CheckoutSessionFailedError(checkout_response)

        # Persist the provider session reference under a row lock so a
        # concurrent creation (double-click, retry) cannot lose-update
        # the metadata JSON. For Viva every issued orderCode must
        # survive: the shopper may complete payment on any session, and
        # both the webhook and the return endpoint resolve the order by
        # whichever code was actually paid.
        #
        # Compare and set: when a concurrent request recorded a session
        # after this one read the order, that session is the answer. This
        # one's link reached nobody, so nobody can pay it: it is not
        # recorded and the hold does not move. A Stripe session is
        # expired; a Viva code is left to its own timeout.
        session_id = str(checkout_response["session_id"])
        with transaction.atomic():
            locked = observed.lock_unchanged(order, provider)
            if locked is not None:
                metadata = locked.metadata or {}
                provider.record_checkout_session(metadata, session_id)
                # The slow payment submitted before it failed, or no link
                # would have been opened: the order can be paid again.
                metadata.pop(PAYMENT_SUBMITTED_KEY, None)
                locked.metadata = metadata
                # The expiry the provider applied: the stock is held
                # until exactly then, and not past it.
                locked.payment_hold_expires_at = checkout_response["expires_at"]
                locked.save(
                    update_fields=["metadata", "payment_hold_expires_at"]
                )
        if locked is None:
            return cls._concurrent_answer(order, provider, session_id, observed)

        return HostedCheckout(
            session_id=session_id,
            checkout_url=checkout_response["checkout_url"],
            status=checkout_response["status"],
            amount=amount,
            provider=checkout_response["provider"],
            expires_at=checkout_response["expires_at"],
        )

    @staticmethod
    def _close_open_intent(order: Order, provider: PaymentProvider) -> bool:
        """End the order's open client-confirmed payment (an older
        order's client-confirmed intent) before a hosted
        link opens, so the two are never payable together; ``False``
        when it may still land. An order with none has nothing open."""
        if not (order.payment_id and provider.supports_payment_intent):
            return True
        try:
            return provider.close_payment(order)
        except Exception as e:
            logger.exception(
                "Could not close the open payment of order %s", order.id
            )
            raise PaymentStatusUnavailableError(order.payment_id) from e

    @staticmethod
    def _reused(
        order: Order, provider: PaymentProvider, live: LiveCheckoutSession
    ) -> HostedCheckout:
        """The answer for a session that is still payable: its own link
        and its own expiry."""
        return HostedCheckout(
            session_id=live.session_id,
            checkout_url=live.checkout_url,
            status="open",
            amount=order.calculate_order_total_amount(),
            provider=provider.code,
            expires_at=live.expires_at,
        )

    @classmethod
    def _concurrent_answer(
        cls,
        order: Order,
        provider: PaymentProvider,
        session_id: str,
        observed: OpenPayment,
    ) -> HostedCheckout:
        """End the session this request opened, which nobody was given,
        and answer with the one a concurrent request recorded. When what
        changed meanwhile is not a session (an intent was opened, the
        order was paid, canceled or given another pay way), no link is the
        answer.

        Runs after the locking transaction committed, outside any
        transaction: it calls the provider.
        """
        order.refresh_from_db()
        try:
            provider.discard_checkout_session(session_id)
        except Exception:
            logger.exception(
                "Checkout session %s of order %s lost a concurrent request "
                "and could not be ended",
                session_id,
                order.id,
            )
        current = OpenPayment.of(order, provider)
        if (
            current.payment_id != observed.payment_id
            or current.status != observed.status
            or current.payment_status != observed.payment_status
            or current.pay_way_id != observed.pay_way_id
        ):
            logger.warning(
                "Payment not opened: order=%s changed during the provider call",
                order.id,
            )
            raise OrderChangedDuringPaymentError(
                f"order {order.id} changed during the provider call"
            )
        try:
            live = provider.live_checkout_session(order)
        except PaymentInProgressError:
            raise
        except Exception as e:
            logger.exception(
                "Checkout session %s of order %s lost a concurrent "
                "request, and the recorded session could not be read",
                session_id,
                order.id,
            )
            raise PaymentStatusUnavailableError(order.payment_id or "") from e
        if live is None:
            raise PaymentStatusUnavailableError(order.payment_id or "")
        return cls._reused(order, provider, live)
