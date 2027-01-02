"""Stripe, over the current tenant's own account."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, cast

import stripe
from django import db as django_db
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money
from djstripe.models import PaymentIntent, Refund

from order.enum.dispute import DisputeReading
from order.enum.payment_standing import PaymentStanding
from order.enum.status import PaymentStatus
from order.exceptions import (
    PaymentInProgressError,
    PaymentStatusUnavailableError,
)
from order.models.order import Order
from order.payments.call_budget import CallBudget
from order.payments.payment_binding import PaymentPurpose, binding_metadata
from order.payments.provider import (
    REFUND_ATTEMPT_METADATA_KEY,
    LiveCheckoutSession,
    PaymentProvider,
    PaymentReading,
    ProviderRefund,
    money_from_minor_units,
)
from tenant import credentials as tenant_credentials

logger = logging.getLogger(__name__)


class StripePaymentProvider(PaymentProvider):
    """Stripe over the current tenant's OWN Stripe account.

    The key comes from ``tenant.credentials.stripe_credentials()`` and is
    passed per call via ``api_key=`` — NEVER assigned to the
    ``stripe.api_key`` module global, which is shared process state and
    a cross-tenant race under ASGI/threads. Webhook verification is
    dj-stripe's job: its UUID-routed webhook view verifies against the
    per-schema ``WebhookEndpoint`` row secret (see
    ``src/tenant/management/commands/bootstrap_stripe.py``).
    """

    code: ClassVar[str] = "stripe"
    display_name: ClassVar[StrOrPromise] = _("Stripe")
    #: A Checkout Session's ``expires_at`` must be 30 minutes to 24 hours
    #: after Stripe receives the request
    #: (https://docs.stripe.com/payments/checkout/managing-limited-inventory).
    #: The margin keeps a 30 minute request from arriving a moment short.
    MIN_SESSION_LIFETIME: ClassVar[timedelta] = timedelta(minutes=30)
    MAX_SESSION_LIFETIME: ClassVar[timedelta] = timedelta(hours=24)
    SESSION_MARGIN: ClassVar[timedelta] = timedelta(minutes=1)
    min_hosted_session: ClassVar[timedelta] = (
        MIN_SESSION_LIFETIME + SESSION_MARGIN
    )
    # Hosted Checkout Sessions pay every order; a client-confirmed
    # PaymentIntent pays a gift-card purchase.
    supports_payment_intent: ClassVar[bool] = True
    supports_hosted_checkout: ClassVar[bool] = True
    refunds_carry_attempt: ClassVar[bool] = True

    @classmethod
    def is_configured_for_tenant(cls) -> bool:

        return bool(tenant_credentials.stripe_credentials()["secret_key"])

    def checkout_session_params(self, order) -> dict[str, Any]:
        """Stripe renders shipping as its own line on the hosted page.

        Viva has no equivalent parameter, which is why this was a
        ``if provider_code == "stripe"`` in the view.
        """
        return {"shipping_price": order.shipping_price}

    def record_checkout_session(
        self, metadata: dict[str, Any], session_id: str
    ) -> None:
        """One live session at a time; a new one replaces the last."""
        metadata["stripe_checkout_session_id"] = session_id

    @classmethod
    def recorded_checkout_session(cls, metadata: dict[str, Any]) -> str | None:
        return metadata.get("stripe_checkout_session_id") or None

    @classmethod
    def issued_references(cls, order: Order) -> list[str]:
        """The session, and the intent an older order holds."""
        session_id = cls.recorded_checkout_session(order.metadata or {})
        intent_id = order.payment_id or ""
        return [
            *([session_id] if session_id else []),
            *([intent_id] if intent_id.startswith("pi_") else []),
        ]

    def live_checkout_session(self, order: Order) -> LiveCheckoutSession | None:
        """The order's Checkout Session while it is ``open``. A
        ``complete`` one was paid (or its payment is being processed)
        while the order is still unpaid: its webhook has not landed. An
        ``expired`` one can no longer be completed."""
        session_id = self.recorded_checkout_session(order.metadata or {})
        if not session_id:
            return None
        try:
            session = stripe.checkout.Session.retrieve(
                session_id, api_key=self.api_key, expand=["payment_intent"]
            )
        except stripe.StripeError as e:
            logger.warning("Checkout Session %s could not be read", session_id)
            raise PaymentStatusUnavailableError(session_id) from e
        if session.status == "complete":
            if self.session_payment_may_land(session):
                raise PaymentInProgressError(
                    f"Checkout Session {session_id} of order {order.id} is "
                    "paid or being paid and the order is unpaid"
                )
            # A delayed method (SEPA Debit) that failed leaves the session
            # ``complete`` for ever: it can no longer be paid.
            return None
        if session.status != "open":
            return None
        return LiveCheckoutSession(
            session_id=session.id,
            checkout_url=session.url,
            expires_at=datetime.fromtimestamp(session.expires_at, tz=UTC),
        )

    #: A PaymentIntent in these states may still take the money, or has.
    INTENT_MAY_LAND: ClassVar[frozenset[str]] = frozenset(
        {"processing", "requires_capture", "requires_action", "succeeded"}
    )

    @classmethod
    def session_payment_may_land(cls, session: Any) -> bool:
        """Whether a ``complete`` session was paid or is being paid:
        ``payment_status`` "paid" or "no_payment_required", or an
        "unpaid" one whose PaymentIntent is still in flight. One whose
        intent failed (``requires_payment_method``, ``canceled``) is gone."""
        if session.payment_status in {"paid", "no_payment_required"}:
            return True
        intent = session.payment_intent
        status = getattr(intent, "status", None) if intent else None
        return status is None or status in cls.INTENT_MAY_LAND

    def discard_checkout_session(self, session_id: str) -> None:
        """Expire it: "After it expires, a customer can't complete a
        Checkout Session" (https://docs.stripe.com/api/checkout/sessions/expire).
        """
        stripe.checkout.Session.expire(session_id, api_key=self.api_key)

    def __init__(self):

        creds = tenant_credentials.stripe_credentials()
        self.api_key: str = creds["secret_key"]
        if not self.api_key:
            # No tenant key — Stripe is unavailable for this tenant,
            # no platform-wide fallback. Fail loudly — the pay-way
            # availability gate should have hidden the provider.
            raise ImproperlyConfigured(
                "Stripe is not configured for this tenant: no "
                "stripe_secret_key on the Tenant."
            )

    def _map_stripe_status(self, stripe_status: str) -> PaymentStatus:
        status_mapping = {
            "requires_payment_method": PaymentStatus.PENDING,
            "requires_confirmation": PaymentStatus.PENDING,
            "requires_action": PaymentStatus.PENDING,
            "processing": PaymentStatus.PROCESSING,
            "requires_capture": PaymentStatus.PROCESSING,
            "succeeded": PaymentStatus.COMPLETED,
            "canceled": PaymentStatus.CANCELED,
        }
        return status_mapping.get(stripe_status, PaymentStatus.FAILED)

    def create_checkout_session(
        self, amount: Money, order_id: str, **kwargs
    ) -> tuple[bool, dict[str, Any]]:
        # Outside the try: a caller that forgets to say what the session
        # is for is a bug to see, not a payment failure to report.
        binding = binding_metadata(kwargs["purpose"], kwargs["subject"])
        try:
            logger.info(
                "Creating Stripe Checkout Session",
                extra={
                    "amount": str(amount.amount),
                    "currency": str(amount.currency),
                    "order_id": order_id,
                },
            )

            currency_code = str(amount.currency).lower()

            # Separate shipping from the total so Stripe can display
            # it as a distinct line on the checkout page. When a
            # discount swallows the item portion (amount is already
            # net of discounts, shipping is not), splitting would
            # produce a negative unit_amount — Stripe rejects that, so
            # collapse to a single line at the full amount instead.
            shipping_price = kwargs.pop("shipping_price", None)
            if (
                shipping_price
                and shipping_price.amount > 0
                and amount.amount > shipping_price.amount
            ):
                line_item_amount = round(
                    (amount.amount - shipping_price.amount) * 100
                )
            else:
                shipping_price = None
                line_item_amount = round(amount.amount * 100)

            success_url = kwargs.get("success_url")
            cancel_url = kwargs.get("cancel_url")

            if not success_url or not cancel_url:
                raise ValueError("success_url and cancel_url are required")

            tenant_schema = getattr(
                django_db.connection, "schema_name", "public"
            )

            checkout_session_data = {
                "mode": "payment",
                "success_url": success_url,
                "cancel_url": cancel_url,
                "line_items": [
                    {
                        "price_data": {
                            "currency": currency_code,
                            "unit_amount": line_item_amount,
                            "product_data": {
                                "name": f"Order #{order_id}",
                                "description": kwargs.get(
                                    "description", "Order payment"
                                ),
                            },
                        },
                        "quantity": 1,
                    }
                ],
                "metadata": {
                    "order_id": order_id,
                    "source": "django_app",
                    # Tag the session with the owning tenant so finance
                    # can attribute revenue when multiple tenants share
                    # one platform Stripe account.
                    "tenant_schema": tenant_schema,
                    **binding,
                },
                "payment_intent_data": {
                    "metadata": {
                        "order_id": order_id,
                        "tenant_schema": tenant_schema,
                        **binding,
                    }
                },
            }

            # The session stops being payable at the instant the order
            # stops holding its stock. Stripe will not expire one sooner
            # than its minimum, so the expiry it applied (returned below)
            # is what the caller records, never the one asked for.
            requested_expiry = kwargs.get("expires_at")
            if requested_expiry is not None:
                now = timezone.now()
                checkout_session_data["expires_at"] = int(
                    max(
                        requested_expiry,
                        now + self.MIN_SESSION_LIFETIME + self.SESSION_MARGIN,
                    ).timestamp()
                )

            # Add shipping as a separate line for UX breakdown
            if shipping_price and shipping_price.amount > 0:
                checkout_session_data["shipping_options"] = [
                    {
                        "shipping_rate_data": {
                            "type": "fixed_amount",
                            "fixed_amount": {
                                "amount": round(shipping_price.amount * 100),
                                "currency": currency_code,
                            },
                            "display_name": "Standard shipping",
                            "delivery_estimate": {
                                "minimum": {
                                    "unit": "business_day",
                                    "value": 5,
                                },
                                "maximum": {
                                    "unit": "business_day",
                                    "value": 7,
                                },
                            },
                        },
                    },
                ]

            customer_id = kwargs.get("customer_id")
            if customer_id:
                checkout_session_data["customer"] = customer_id
            else:
                checkout_session_data["customer_creation"] = "always"

            customer_email = kwargs.get("customer_email")
            if customer_email and not customer_id:
                checkout_session_data["customer_email"] = customer_email

            subscriber_id = kwargs.get("subscriber_id")
            if subscriber_id:
                subscriber_key = getattr(
                    settings,
                    "DJSTRIPE_SUBSCRIBER_CUSTOMER_KEY",
                    "djstripe_subscriber",
                )
                checkout_session_data["metadata"][subscriber_key] = str(
                    subscriber_id
                )

            session = stripe.checkout.Session.create(
                **checkout_session_data, api_key=self.api_key
            )

            logger.info(
                "Stripe Checkout Session created successfully",
                extra={
                    "session_id": session.id,
                    "order_id": order_id,
                },
            )

            return True, {
                "session_id": session.id,
                "checkout_url": session.url,
                "status": "created",
                "amount": str(amount.amount),
                "currency": str(amount.currency),
                "provider": "stripe",
                "expires_at": datetime.fromtimestamp(
                    session.expires_at, tz=UTC
                ),
            }

        except stripe.StripeError as e:
            logger.exception(
                "Stripe Checkout Session creation failed",
                extra={"order_id": order_id, "error": str(e)},
            )
            return False, {"error": str(e), "stripe_error": True}
        except Exception as e:
            logger.exception(
                "Checkout Session creation failed",
                extra={"order_id": order_id, "error": str(e)},
            )
            return False, {"error": str(e)}

    def close_payment(self, order: Order) -> bool:
        """Cancel the order's PaymentIntent, which has no expiry of its own.

        A hosted Checkout Session ends at its ``expires_at`` (the stored
        hold) and records no ``payment_id`` on the order, so it has nothing
        to cancel here and waits for the hold like any link. An intent
        the order records (an older order's client-confirmed one, which
        checkout no longer creates) stays confirmable until canceled, so it
        is canceled here before the stock is released.
        Stripe refuses once the intent is processing or succeeded (or
        belongs to a Checkout Session, which can only be expired); the
        intent is then read back and the order stays open unless it is
        already canceled.
        """
        payment_id = order.payment_id or ""
        if not payment_id.startswith("pi_"):
            return super().close_payment(order)
        try:
            intent = stripe.PaymentIntent.cancel(
                payment_id,
                cancellation_reason="abandoned",
                api_key=self.api_key,
            )
        except stripe.InvalidRequestError:
            intent = stripe.PaymentIntent.retrieve(
                payment_id, api_key=self.api_key
            )
        return intent.status == "canceled"

    #: One call of :meth:`read_payment` or :meth:`end_payment`.
    CALL_TIMEOUT_SECONDS: ClassVar[int] = 15

    def _client(self, reference: str) -> stripe.StripeClient:
        """A client whose one call stays inside the step's budget: the
        SDK's own waits 80 seconds and retries twice."""
        budget = self.budget or CallBudget(self.CALL_TIMEOUT_SECONDS)
        timeout = budget.timeout(self.CALL_TIMEOUT_SECONDS)
        if timeout is None:
            logger.warning("No time left to ask Stripe about %s", reference)
            raise PaymentStatusUnavailableError(reference)
        return stripe.StripeClient(
            self.api_key,
            http_client=stripe.RequestsClient(timeout=timeout),
            max_network_retries=0,
        )

    def read_payment(self, order: Order) -> PaymentReading:
        """From the order's Checkout Session, and the intent an older order
        still holds. A ``complete`` session with its payment "unpaid" is a
        delayed method (a bank debit) the buyer submitted: it lands or
        fails in days (:meth:`session_payment_may_land`)."""
        session_id = self.recorded_checkout_session(order.metadata or {})
        intent_id = order.payment_id or ""
        payable: list[str] = []
        try:
            if session_id:
                session = self._client(
                    session_id
                ).v1.checkout.sessions.retrieve(
                    session_id, params={"expand": ["payment_intent"]}
                )
                if session.status == "open":
                    payable.append(session_id)
                elif session.status == "complete":
                    if session.payment_status != "unpaid":
                        return PaymentReading(PaymentStanding.IN_PROGRESS)
                    if self.session_payment_may_land(session):
                        return PaymentReading(PaymentStanding.SUBMITTED)
            if intent_id.startswith("pi_"):
                intent = self._client(intent_id).v1.payment_intents.retrieve(
                    intent_id
                )
                if intent.status in {
                    "succeeded",
                    "processing",
                    "requires_capture",
                }:
                    return PaymentReading(PaymentStanding.IN_PROGRESS)
                if intent.status != "canceled":
                    payable.append(intent_id)
        except stripe.StripeError as e:
            logger.warning(
                "The payment of order %s could not be read", order.id
            )
            raise PaymentStatusUnavailableError(session_id or intent_id) from e
        if payable:
            return PaymentReading(PaymentStanding.PAYABLE, tuple(payable))
        return PaymentReading(PaymentStanding.ENDED)

    def end_payment(
        self, order: Order, payable: tuple[str, ...]
    ) -> PaymentReading:
        """Stripe expires only an ``open`` session
        (https://docs.stripe.com/api/checkout/sessions/expire) and cancels
        no intent past the point of no return; it answers either with an
        error, and what is read afterwards decides."""
        for reference in payable:
            client = self._client(reference)
            try:
                if reference.startswith("pi_"):
                    client.v1.payment_intents.cancel(
                        reference, params={"cancellation_reason": "abandoned"}
                    )
                else:
                    client.v1.checkout.sessions.expire(reference)
            except stripe.InvalidRequestError:
                logger.info("Stripe would not end %s; reading it", reference)
            except stripe.StripeError as e:
                logger.warning("Stripe did not answer the end of %s", reference)
                raise PaymentStatusUnavailableError(reference) from e
        return self.read_payment(order)

    def process_payment(
        self,
        amount: Money,
        order_id: str,
        *,
        order_uuid: str,
        customer_email: str,
        purpose: PaymentPurpose,
        subject: str,
    ) -> tuple[bool, dict[str, Any]]:
        """Mint a client-confirmed PaymentIntent for *amount*.

        Bound to what it pays for (``purpose``/``subject``, the binding
        metadata), and idempotent on ``order_uuid``: the same purchase
        asked again gets the same intent back. Its ``client_secret`` is a
        bearer credential and is never logged.
        """
        binding = binding_metadata(purpose, subject)
        try:
            logger.info(
                "Processing Stripe payment",
                extra={
                    "amount": str(amount.amount),
                    "currency": str(amount.currency),
                    "order_id": order_id,
                },
            )

            stripe_amount = round(amount.amount * 100)
            currency_code = str(amount.currency).lower()

            # Build comprehensive metadata for tracking. `tenant_schema`
            # lets finance attribute each Stripe charge to the originating
            # tenant when they all share one platform Stripe account —
            # without it, webside.gr and tenant-b revenue are indistinguishable
            # in the Stripe dashboard. The Tenant model carries an optional
            # `stripe_connect_account_id`; when it's set and full Stripe
            # Connect is wired up, we'll also pass `stripe_account=...` on
            # every Stripe call to route charges to the tenant's own account.

            tenant_schema = getattr(
                django_db.connection, "schema_name", "public"
            )
            metadata = {
                "order_id": order_id,
                "source": "django_app",
                "tenant_schema": tenant_schema,
                **binding,
            }
            tenant = getattr(django_db.connection, "tenant", None)
            tenant_connect_id = (
                getattr(tenant, "stripe_connect_account_id", None)
                if tenant
                else None
            )
            if tenant_connect_id:
                metadata["tenant_stripe_account"] = tenant_connect_id

            if customer_email:
                metadata["customer_email"] = customer_email

            payment_intent_data = {
                "amount": stripe_amount,
                "currency": currency_code,
                "metadata": metadata,
                "automatic_payment_methods": {
                    "enabled": True,
                },
            }

            stripe_pi = stripe.PaymentIntent.create(
                **payment_intent_data,
                idempotency_key=f"order_{order_uuid}",
                api_key=self.api_key,
            )
            logger.info("Stripe PaymentIntent created: %s", stripe_pi.id)

            try:
                djstripe_pi = PaymentIntent.sync_from_stripe_data(
                    stripe_pi, api_key=self.api_key
                )
                logger.info(
                    f"PaymentIntent synced to dj-stripe: {djstripe_pi.id}"
                )
            except Exception as sync_error:
                logger.warning(
                    f"Failed to sync PaymentIntent to dj-stripe: {sync_error}"
                )

            payment_data = {
                "payment_id": stripe_pi.id,
                "status": self._map_stripe_status(stripe_pi.status),
                "amount": str(amount.amount),
                "currency": str(amount.currency),
                "provider": "stripe",
                "client_secret": stripe_pi.client_secret,
                "requires_action": stripe_pi.status == "requires_action",
                "next_action": stripe_pi.next_action,
            }

            logger.info(
                "Stripe payment intent created successfully",
                extra={
                    "payment_intent_id": stripe_pi.id,
                    "status": stripe_pi.status,
                    "order_id": order_id,
                },
            )

            return True, payment_data

        except stripe.StripeError as e:
            logger.exception(
                "Stripe payment processing failed",
                extra={"order_id": order_id, "error": str(e)},
            )
            return False, {"error": str(e), "stripe_error": True}
        except Exception as e:
            logger.exception(
                "Payment processing failed",
                extra={"order_id": order_id, "error": str(e)},
            )
            return False, {"error": str(e)}

    #: Refund statuses (docs.stripe.com/api/refunds/object) that mean Stripe
    #: took the refund on: ``succeeded`` (a partial refund reports it too)
    #: and ``pending`` (asynchronous methods; the amount is committed
    #: against the charge from this point). ``requires_action`` waits on the
    #: customer, and ``failed`` / ``canceled`` returned nothing, so none of
    #: those is a refund that was made.
    _ACCEPTED_REFUND_STATUSES: ClassVar[frozenset[str]] = frozenset(
        {"succeeded", "pending"}
    )
    #: Refund statuses that returned nothing
    #: (docs.stripe.com/api/refunds/object).
    _FAILED_REFUND_STATUSES: ClassVar[frozenset[str]] = frozenset(
        {"failed", "canceled"}
    )

    def refund_payment(
        self, payment_id: str, amount: Money, *, idempotency_key: str
    ) -> tuple[bool, dict[str, Any]]:
        """Refund ``amount`` of the PaymentIntent ``payment_id``.

        ``idempotency_key`` goes to Stripe as the ``Idempotency-Key`` of the
        request: Stripe keeps the first answer for a key for at least 24
        hours and, asked again with the same parameters, returns it instead
        of refunding twice. That is what makes a retry after a timeout safe.
        Reusing a key with different parameters is an error on Stripe's side.

        The request is built before the ``try``: only an error from the call
        itself, or after it, may follow a refund Stripe made.
        """

        tenant_schema = getattr(django_db.connection, "schema_name", "public")
        minor_units = round(amount.amount * amount.currency.sub_unit)
        logger.info(
            "Processing Stripe refund",
            extra={
                "payment_id": payment_id,
                "amount": str(amount.amount),
                "idempotency_key": idempotency_key,
            },
        )
        try:
            stripe_refund = stripe.Refund.create(
                payment_intent=payment_id,
                amount=minor_units,
                # Echo the tenant back on the refund for finance
                # reconciliation, and the attempt, so a refund whose answer
                # was lost is found by it (``find_refunds``).
                metadata={
                    "tenant_schema": tenant_schema,
                    REFUND_ATTEMPT_METADATA_KEY: idempotency_key,
                },
                idempotency_key=idempotency_key,
                api_key=self.api_key,
            )

            try:
                djstripe_refund = Refund.sync_from_stripe_data(
                    stripe_refund, api_key=self.api_key
                )
                logger.info(f"Refund synced to dj-stripe: {djstripe_refund.id}")
            except Exception as sync_error:
                logger.warning(
                    f"Failed to sync Refund to dj-stripe: {sync_error}"
                )

            if stripe_refund.status not in self._ACCEPTED_REFUND_STATUSES:
                logger.error(
                    "Stripe did not take the refund on: refund=%s status=%s "
                    "payment=%s",
                    stripe_refund.id,
                    stripe_refund.status,
                    payment_id,
                )
                return False, {
                    "error": (
                        f"Stripe refund {stripe_refund.id} is "
                        f"{stripe_refund.status}, not completed."
                    ),
                    "refund_id": stripe_refund.id,
                    "stripe_status": stripe_refund.status,
                    "stripe_error": True,
                }

            return True, {
                "refund_id": stripe_refund.id,
                "amount": str(
                    money_from_minor_units(
                        stripe_refund.amount, stripe_refund.currency
                    ).amount
                ),
                "payment_id": payment_id,
                "stripe_status": stripe_refund.status,
            }

        except stripe.StripeError as e:
            logger.exception(
                "Stripe refund failed",
                extra={"payment_id": payment_id, "error": str(e)},
            )
            return False, {
                "error": str(e),
                "stripe_error": True,
                # Stripe may have made the refund before the connection
                # dropped or its servers failed; any other error means it
                # refused.
                "outcome_unknown": isinstance(
                    e, stripe.APIConnectionError | stripe.APIError
                ),
                # Stripe saves an idempotent result only once the endpoint
                # starts executing (docs.stripe.com/api/idempotent_requests):
                # a request refused before that (a key reused with other
                # parameters, a rate limit, a key rotated or revoked) made
                # nothing and says nothing about an earlier one.
                "not_sent": isinstance(
                    e,
                    stripe.IdempotencyError
                    | stripe.RateLimitError
                    | stripe.AuthenticationError
                    | stripe.PermissionError,
                ),
            }
        except Exception as e:
            logger.exception(
                "Refund failed",
                extra={"payment_id": payment_id, "error": str(e)},
            )
            return False, {"error": str(e), "outcome_unknown": True}

    def find_refunds(
        self,
        order: Order,
        payment_id: str,
        amount: Money,
        *,
        idempotency_key: str,
    ) -> list[ProviderRefund] | None:
        """The refund of the PaymentIntent *payment_id* that carries
        *idempotency_key* in its metadata (``refund_payment`` puts it
        there), read with the list-refunds call, which filters by
        ``payment_intent`` but not by metadata. ``succeeded`` and
        ``pending`` are a refund made, ``failed`` and ``canceled`` one that
        was not; ``requires_action`` is no decision. ``None`` when Stripe
        could not be read."""
        found = []
        try:
            for refund in stripe.Refund.list(
                payment_intent=payment_id, limit=100, api_key=self.api_key
            ).auto_paging_iter():
                if self.refund_attempt_key(refund) != idempotency_key:
                    continue
                if refund.status in self._ACCEPTED_REFUND_STATUSES:
                    made = True
                elif refund.status in self._FAILED_REFUND_STATUSES:
                    made = False
                else:
                    continue
                found.append(
                    ProviderRefund(
                        refund_id=refund.id,
                        amount=money_from_minor_units(
                            refund.amount, refund.currency
                        ),
                        made=made,
                    )
                )
        except stripe.StripeError:
            logger.exception(
                "Stripe refund lookup failed",
                extra={"payment_id": payment_id},
            )
            return None
        return found

    #: Every other status of a Stripe dispute has closed without taking the
    #: money (``won``, ``warning_closed``, ``prevented``).
    _DISPUTE_READINGS: ClassVar[dict[str, DisputeReading]] = {
        "lost": DisputeReading.LOST,
        "needs_response": DisputeReading.OPEN,
        "under_review": DisputeReading.OPEN,
        "warning_needs_response": DisputeReading.OPEN,
        "warning_under_review": DisputeReading.OPEN,
    }

    def read_disputes(self, payment_id: str) -> dict[str, DisputeReading]:
        try:
            return {
                dispute.id: self._DISPUTE_READINGS.get(
                    dispute.status, DisputeReading.WON
                )
                for dispute in self._client(payment_id)
                .v1.disputes.list({"payment_intent": payment_id, "limit": 100})
                .auto_paging_iter()
            }
        except stripe.StripeError as e:
            logger.warning(
                "The disputes of Stripe payment %s could not be read",
                payment_id,
            )
            raise PaymentStatusUnavailableError(payment_id) from e

    def refunded_total(
        self, payment_intent_id: str, *, since: datetime | None
    ) -> tuple[Decimal, Decimal]:
        """What the refunds of a PaymentIntent return NOW, and how much of it
        was refunded from *since* on (nothing for ``None``): the succeeded
        and pending ones, so a refund that failed counts no longer, whichever
        event is read first. Raises ``stripe.StripeError``."""
        total = later = Decimal(0)
        for refund in stripe.Refund.list(
            payment_intent=payment_intent_id,
            limit=100,
            api_key=self.api_key,
        ).auto_paging_iter():
            if refund.status not in self._ACCEPTED_REFUND_STATUSES:
                continue
            amount = money_from_minor_units(
                refund.amount, refund.currency
            ).amount
            total += amount
            # ``created`` is in whole seconds, so a refund made in the
            # second of *since* counts as made after it.
            if since is not None and refund.created >= int(since.timestamp()):
                later += amount
        return total, later

    @staticmethod
    def refund_attempt_key(refund) -> str | None:
        """The refund attempt's key a refund carries in its metadata
        (``refund_payment`` puts it there), or ``None`` for a refund this app
        did not make (a dashboard refund)."""
        metadata = refund.metadata
        if metadata is None or REFUND_ATTEMPT_METADATA_KEY not in metadata:
            return None
        return metadata[REFUND_ATTEMPT_METADATA_KEY]

    def retrieve_refund(self, refund_id: str) -> stripe.Refund:
        """The refund as Stripe holds it NOW (``re_...``). A refund event
        is a snapshot of the moment it was raised and events are not
        delivered in order, so what a refund is, and whether it counts, is
        read here, never from an event's own status. Raises
        ``stripe.StripeError``."""
        return stripe.Refund.retrieve(refund_id, api_key=self.api_key)

    def confirm_refund(
        self, order: Order, payment_id: str, amount: Money, reference: str
    ) -> ProviderRefund | None:
        """The Stripe refund *reference* (``re_...``), retrieved by id: it
        must be a refund of this PaymentIntent for exactly *amount*, and
        ``succeeded``/``pending`` (made) or ``failed``/``canceled`` (not
        made); ``requires_action`` is no decision."""
        try:
            refund = self.retrieve_refund(reference)
        except stripe.StripeError:
            logger.exception(
                "Stripe refund lookup failed",
                extra={"payment_id": payment_id},
            )
            return None
        if refund.payment_intent != payment_id:
            return None
        moved = money_from_minor_units(refund.amount, refund.currency)
        if moved != amount:
            return None
        if refund.status in self._ACCEPTED_REFUND_STATUSES:
            made = True
        elif refund.status in self._FAILED_REFUND_STATUSES:
            made = False
        else:
            return None
        return ProviderRefund(refund_id=refund.id, amount=moved, made=made)

    def get_payment_status(
        self, payment_id: str
    ) -> tuple[PaymentStatus, dict[str, Any]]:
        try:
            logger.info(
                "Getting Stripe payment status",
                extra={"payment_id": payment_id},
            )

            stripe_pi = stripe.PaymentIntent.retrieve(
                payment_id, api_key=self.api_key
            )
            djstripe_pi = PaymentIntent.sync_from_stripe_data(
                stripe_pi, api_key=self.api_key
            )

            status = self._map_stripe_status(stripe_pi.status)
            status_data = {
                "payment_id": payment_id,
                "raw_status": stripe_pi.status,
                "provider": "stripe",
                "amount": float(
                    money_from_minor_units(
                        stripe_pi.amount, stripe_pi.currency
                    ).amount
                ),
                "currency": stripe_pi.currency.upper(),
                "created": stripe_pi.created,
                "last_updated": djstripe_pi.created if djstripe_pi else None,
                # What the intent was created for (``payment_binding``).
                "metadata": dict(cast("dict[str, str]", stripe_pi.metadata)),
            }

            return status, status_data

        except Exception as e:
            logger.exception(
                "Failed to get Stripe payment status",
                extra={"payment_id": payment_id, "error": str(e)},
            )
            raise PaymentStatusUnavailableError(payment_id) from e
