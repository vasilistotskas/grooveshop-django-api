"""Viva Wallet, over the current tenant's own account."""

from __future__ import annotations

import logging
import math
from base64 import b64encode
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from django.core import cache as django_cache
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from order.enum.status import PaymentStatus
from order.exceptions import (
    PaymentInProgressError,
    PaymentStatusUnavailableError,
    ProviderTransactionUnknownError,
)
from order.models.order import Order
from order.payments.provider import (
    LandedCharge,
    LiveCheckoutSession,
    PaymentProvider,
    ProviderRefund,
    alpha_currency,
    provider_amount,
)
from order.payments.viva_status_ids import (
    VIVA_MONEY_TAKEN_STATUS_IDS,
    VIVA_REFUND_TRANSACTION_TYPE_IDS,
    VIVA_STATUS_ERROR,
    VIVA_STATUS_FINISHED,
)
from tenant import credentials as tenant_credentials
lazy from order.payments import payment_hold

logger = logging.getLogger(__name__)


# Why a Viva refund was refused before anything was sent (the order's
# history shows it to staff).
VIVA_REFUND_NEEDS_BASIC_PAIR = (
    "Not sent: this store's Viva Wallet Merchant ID and API Key are "
    "missing. Add them to the store's Viva Wallet settings, then refund "
    "again."
)


def order_viva_codes_in_order(order) -> list[str]:
    """The order's Viva orderCodes, oldest first, as they were issued."""
    metadata = order.metadata or {}
    return [
        str(code) for code in (metadata.get("viva_order_codes") or []) if code
    ]


def order_viva_codes(order) -> set[str]:
    """Every Viva orderCode ever issued for this order.

    Each ``create_checkout_session`` mints a fresh code and appends it to
    ``metadata['viva_order_codes']``
    (:meth:`VivaWalletPaymentProvider.record_checkout_session`). The
    webhook's resolver matches the same list in SQL
    (``order.webhooks.viva.tenants.viva_order_code_q``).
    """
    # Exactly what the resolver matches, nothing more: ``payment_id``
    # holds a TransactionId once an order is paid, never an orderCode.
    return set(order_viva_codes_in_order(order))


class VivaWalletPaymentProvider(PaymentProvider):
    DEMO_AUTH_URL = "https://demo-accounts.vivapayments.com/connect/token"
    LIVE_AUTH_URL = "https://accounts.vivapayments.com/connect/token"
    DEMO_API_URL = "https://demo-api.vivapayments.com"
    LIVE_API_URL = "https://api.vivapayments.com"
    DEMO_CHECKOUT_URL = "https://demo.vivapayments.com"
    LIVE_CHECKOUT_URL = "https://www.vivapayments.com"
    # Refund (DELETE /api/transactions/{id}) uses the checkout domain per Viva docs.
    DEMO_TRANSACTIONS_URL = "https://demo.vivapayments.com"
    LIVE_TRANSACTIONS_URL = "https://www.vivapayments.com"

    code: ClassVar[str] = "viva_wallet"
    display_name: ClassVar[StrOrPromise] = _("Viva Wallet")
    #: ``paymentTimeout`` is a number of seconds, 1800 by default; 65535
    #: means the order never expires, so it is also the largest finite
    #: lifetime this can ask for
    #: (https://developer.viva.com/apis-for-payments/payment-api).
    MAX_PAYMENT_TIMEOUT: ClassVar[timedelta] = timedelta(seconds=65534)
    #: Retrieve order's ``StateId``: "0 (Pending) 1 (Expired) 2 (Canceled)
    #: 3 (Paid)" (payment-api.yaml).
    STATE_PENDING: ClassVar[int] = 0
    STATE_PAID: ClassVar[int] = 3
    STATES: ClassVar[frozenset[int]] = frozenset({0, 1, 2, 3})
    #: The zone Viva's offset-less ``ExpirationDate`` is written in.
    TIME_ZONE: ClassVar[ZoneInfo] = ZoneInfo("Europe/Athens")
    #: A read made while a shopper waits for their payment link.
    READ_TIMEOUT_SECONDS: ClassVar[int] = 15
    # Hosted redirect only: there is no intent to confirm, and the order
    # is paid through ``create_checkout_session``.
    supports_payment_intent: ClassVar[bool] = False
    supports_hosted_checkout: ClassVar[bool] = True

    @classmethod
    def is_configured_for_tenant(cls) -> bool:

        return not cls._missing_credentials(
            tenant_credentials.viva_wallet_credentials()
        )

    @staticmethod
    def _missing_credentials(creds) -> list[str]:
        """The credentials a Viva store lacks. Every one is needed: the
        OAuth pair mints payment orders, the Basic pair (Merchant ID, API
        Key) reads them (Retrieve order) and refunds."""
        present = {
            "merchant_id": creds["merchant_id"],
            "api_key": creds["api_key"],
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
        }
        return [name for name, value in present.items() if not value]

    def record_checkout_session(
        self, metadata: dict[str, Any], session_id: str
    ) -> None:
        """Every issued orderCode must survive.

        The shopper may complete payment on ANY session Viva has issued
        for this order, and both the webhook and the return endpoint
        resolve the order by whichever code was actually paid — from
        this list (see ``viva_order_code_q``). Replacing the previous
        code would strand a payment made on it.
        """
        codes = metadata.get("viva_order_codes") or []
        if session_id not in codes:
            codes.append(session_id)
        metadata["viva_order_codes"] = codes

    @classmethod
    def recorded_checkout_session(cls, metadata: dict[str, Any]) -> str | None:
        codes = metadata.get("viva_order_codes") or []
        return str(codes[-1]) if codes else None

    def live_checkout_session(self, order: Order) -> LiveCheckoutSession | None:
        """The newest of the order's payment orders Viva still reads as
        Pending, from ``GET /api/orders/{orderCode}`` (Retrieve order):
        ``StateId`` 0 Pending, 1 Expired, 2 Canceled, 3 Paid.

        Every code is read, because a payment on any of them is the
        order's (``viva_order_code_q``): one that reads Paid while the
        order is unpaid means the webhook has not landed. Viva forgets a
        payment order some time after it ends and answers 404; that
        means "gone" only once the order's hold and the grace window
        have ended (``payment_hold.hold_ended``: the latest any of its
        codes could have been payable). A 404 for a code that could
        still be payable is an answer Viva cannot give, so it is
        "unreadable", never "gone".
        """

        live: LiveCheckoutSession | None = None
        for code, state in self._readable_payment_orders(order):
            if state["StateId"] == self.STATE_PENDING and live is None:
                expires_at = self._expiration(state)
                if expires_at > timezone.now():
                    live = LiveCheckoutSession(
                        session_id=code,
                        checkout_url=self._checkout_link(code),
                        expires_at=expires_at,
                    )
        return live

    def _readable_payment_orders(
        self, order: Order
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """The order's payment orders Viva knows, newest first, none Paid;
        raises as :meth:`live_checkout_session` describes."""
        for code in reversed(order_viva_codes_in_order(order)):
            state = self._payment_order(code)
            if state is None:
                if payment_hold.hold_ended(order):
                    continue
                logger.warning(
                    "Viva does not know payment order %s, still in its hold",
                    code,
                )
                raise PaymentStatusUnavailableError(code)
            state_id = state.get("StateId")
            if state_id not in self.STATES:
                # An answer that names no known state says nothing about
                # whether the link can still be paid: never minted past.
                logger.warning(
                    "Viva answered payment order %s with no known StateId",
                    code,
                )
                raise PaymentStatusUnavailableError(code)
            if state_id == self.STATE_PAID:
                raise PaymentInProgressError(
                    f"Viva payment order {code} of order {order.id} is paid "
                    "and the order is unpaid"
                )
            yield code, state

    def _pending_codes(self, order: Order) -> list[str]:
        return [
            code
            for code, state in self._readable_payment_orders(order)
            if state["StateId"] == self.STATE_PENDING
        ]

    def end_payment(self, order: Order) -> bool:
        """Cancel every payment order that can still be paid and read Viva
        back: none may be left Pending.

        What a cancel does while the code is being paid, or just after, is
        not documented and was not measured: so the transactions are read
        too, before the first cancel (a code that took money is never
        canceled) and after the last. A payment decided later still lands
        (``PaymentReviewService.record_payment_after_cancel``).
        """
        pending = self._pending_codes(order)
        if self._payment_may_land(order):
            return False
        for code in pending:
            if not self._cancel_payment_order(code):
                return False
        return not pending or not (
            self._pending_codes(order) or self._payment_may_land(order)
        )

    def _payment_may_land(self, order: Order) -> bool:
        """Whether Viva lists a payment on one of the order's payment
        orders that did not end in error (``StatusId`` ``E``, a declined
        card): it took the money, or may still."""
        return any(
            row.get("StatusId") != VIVA_STATUS_ERROR
            for code in order_viva_codes_in_order(order)
            for row in self._readable_transactions(code)
        )

    def _cancel_payment_order(self, code: str) -> bool:
        """Viva's Cancel payment order; True when its body says it was done.

        The HTTP status does not: an unknown code answers 200 too, with
        ``Success: false`` and ``ErrorCode: 404``. A pending, an expired
        and an already canceled one all succeed (demo, 2026-12-06)."""
        try:
            response = requests.delete(
                f"{self.transactions_url}/api/orders/{code}",
                headers={"Authorization": self._get_basic_auth_header()},
                timeout=self.READ_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            body = response.json()
        except (requests.RequestException, ValueError) as e:
            logger.warning("Viva did not answer the cancel of %s", code)
            raise PaymentStatusUnavailableError(code) from e
        if (
            isinstance(body, dict)
            and body.get("Success") is True
            and body.get("ErrorCode") == 0
        ):
            return True
        logger.warning(
            "Viva refused to cancel payment order %s: ErrorCode=%s",
            code,
            body.get("ErrorCode") if isinstance(body, dict) else None,
        )
        return False

    def _payment_order(self, code: str) -> dict[str, Any] | None:
        """Viva's Retrieve order for *code*, ``None`` when Viva answers
        404 ("Specified order code does not exist or is invalid").

        A store without the Merchant ID and API Key cannot read it: the
        order is unreadable (``PaymentStatusUnavailableError``, a 503), as
        when Viva cannot be reached, and nothing is sent. Checkout offers
        Viva only with all four values, but an order placed earlier can
        ask after the store lost them."""

        if not self.has_basic_credentials:
            logger.warning(
                "Viva payment order %s not read: the store has no Viva "
                "Merchant ID and API Key",
                code,
            )
            raise PaymentStatusUnavailableError(code)
        try:
            response = requests.get(
                f"{self.transactions_url}/api/orders/{code}",
                headers={"Authorization": self._get_basic_auth_header()},
                timeout=self.READ_TIMEOUT_SECONDS,
            )
        except requests.RequestException as e:
            logger.warning("Viva could not be reached for %s", code)
            raise PaymentStatusUnavailableError(code) from e
        if response.status_code == 404:
            return None
        try:
            response.raise_for_status()
            body = response.json()
        except (requests.HTTPError, ValueError) as e:
            logger.warning(
                "Viva answered %s for payment order %s",
                response.status_code,
                code,
            )
            raise PaymentStatusUnavailableError(code) from e
        if not isinstance(body, dict):
            # A list, ``null`` or a scalar is no payment order: unreadable,
            # never "gone" (a 404 is the only "gone").
            logger.warning(
                "Viva answered payment order %s with no object", code
            )
            raise PaymentStatusUnavailableError(code)
        return body

    def _expiration(self, state: dict[str, Any]) -> datetime:
        """``ExpirationDate`` as an aware instant. Viva writes it without
        an offset, in Greek local time (read on demo 2026-11-21: a code
        created with our 22:36:55+02:00 expiry reads
        ``2026-11-20T22:36:55.457``)."""
        try:
            # ``fold=1``: an ambiguous wall time (the hour repeated when
            # summer time ends) is the later of its two instants, so a code
            # that is still payable is never taken for expired early; the
            # other way, the worst is returning a link about to expire.
            # As UTC: an aware time in the repeated hour compares unequal
            # to every other zone's (PEP 495), so it is not passed on.
            return (
                datetime.fromisoformat(state["ExpirationDate"])
                .replace(tzinfo=self.TIME_ZONE, fold=1)
                .astimezone(UTC)
            )
        except (KeyError, TypeError, ValueError) as e:
            code = str(state.get("OrderCode", ""))
            logger.warning(
                "Viva's ExpirationDate of %s could not be read", code
            )
            raise PaymentStatusUnavailableError(code) from e

    def _checkout_link(self, code: str) -> str:
        return f"{self.checkout_url}/web/checkout?ref={code}"

    def _order_transactions(
        self, order_code: str, *, timeout: int
    ) -> list[dict[str, Any]]:
        """Every transaction Viva holds for the payment order *order_code*
        (``GET /api/transactions/?ordercode=``, Basic auth, the call Viva
        documents for the ISV API). Raises what ``requests`` raises, and
        ``TypeError`` for an answer with no ``Transactions`` list: only an
        explicit empty list says the code holds none."""

        response = requests.get(
            f"{self.transactions_url}/api/transactions/",
            headers={"Authorization": self._get_basic_auth_header()},
            params={"ordercode": order_code},
            timeout=timeout,
        )
        response.raise_for_status()
        body = response.json()
        rows = body.get("Transactions") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise TypeError(
                f"Viva listed payment order {order_code} with no Transactions"
            )
        return rows

    def _readable_transactions(self, code: str) -> list[dict[str, Any]]:
        """:meth:`_order_transactions` for a read that decides something:
        one that failed raises ``PaymentStatusUnavailableError``."""
        try:
            return self._order_transactions(
                code, timeout=self.READ_TIMEOUT_SECONDS
            )
        except Exception as e:
            logger.warning(
                "Viva payments of payment order %s could not be read", code
            )
            raise PaymentStatusUnavailableError(code) from e

    def landed_charges(self, order: Order) -> list[LandedCharge]:
        """The payments Viva took on the order's payment orders: in a
        status of money taken (``VIVA_MONEY_TAKEN_STATUS_IDS``: finished,
        refunded since, or disputed), for a positive amount and with no
        ``ParentId``, which a refund carries (its amount is negative and
        its parent is the payment it reverses; seen on a demo refund
        2026-11-08). Every code is read: a payment on any of them is the
        order's (``viva_order_code_q``).

        Raises ``PaymentStatusUnavailableError`` when a code could not be
        read, or the store has no Merchant ID and API Key to read it with.
        """
        if not self.has_basic_credentials:
            logger.warning(
                "Viva payments of order %s not read: the store has no Viva "
                "Merchant ID and API Key",
                order.id,
            )
            raise PaymentStatusUnavailableError(str(order.id))
        landed: list[LandedCharge] = []
        for code in order_viva_codes_in_order(order):
            for row in self._readable_transactions(code):
                status_id = row.get("StatusId")
                if not (
                    status_id in VIVA_MONEY_TAKEN_STATUS_IDS
                    and not row.get("ParentId")
                    and row.get("TransactionId")
                ):
                    continue
                amount = provider_amount(row.get("Amount"))
                if amount is None:
                    # A finished payment whose amount cannot be read is an
                    # answer that cannot be read, never "no payment".
                    logger.warning(
                        "Viva payment order %s lists an unreadable amount",
                        code,
                    )
                    raise PaymentStatusUnavailableError(code)
                if amount > 0:
                    landed.append(
                        LandedCharge(
                            order_code=code,
                            transaction_id=str(row["TransactionId"]),
                            status_id=str(status_id),
                            amount=amount,
                        )
                    )
        return landed

    def __init__(self):

        creds = tenant_credentials.viva_wallet_credentials()
        self.merchant_id = creds["merchant_id"]
        self.api_key = creds["api_key"]
        self.client_id = creds["client_id"]
        self.client_secret = creds["client_secret"]
        # Both tenant-only, no settings fallback: the source code is a
        # per-merchant Smart Checkout identifier, and live/demo mode
        # follows the tenant's own Viva account.
        self.source_code = creds["source_code"] or "Default"
        self.live_mode = creds["live_mode"]

        # Each call is gated by what it needs. The offer needs all four
        # (``is_configured_for_tenant``); the OAuth pair is what every
        # payment-order and webhook call uses, so it is required here; the
        # Basic pair is checked where it is used (``_get_basic_auth_header``),
        # so a store with only the OAuth pair still settles its webhooks.
        if not (self.client_id and self.client_secret):
            # The pay-way availability gate
            # (``PayWayService.is_provider_configured``) should have hidden
            # the provider and order-create should have rejected it before
            # this constructor ever runs.
            raise ImproperlyConfigured(
                "Viva Wallet is not configured for this tenant: no "
                "viva_wallet_client_id/viva_wallet_client_secret set on "
                "the Tenant."
            )

        if self.live_mode:
            self.auth_url = self.LIVE_AUTH_URL
            self.api_url = self.LIVE_API_URL
            self.checkout_url = self.LIVE_CHECKOUT_URL
            self.transactions_url = self.LIVE_TRANSACTIONS_URL
        else:
            self.auth_url = self.DEMO_AUTH_URL
            self.api_url = self.DEMO_API_URL
            self.checkout_url = self.DEMO_CHECKOUT_URL
            self.transactions_url = self.DEMO_TRANSACTIONS_URL

        # Scope the token cache key by environment so switching
        # Tenant.viva_wallet_live_mode does not leak a demo token into
        # live calls (or vice versa) for the remaining TTL window.
        self.token_cache_key = (
            f"viva_wallet_access_token_{'live' if self.live_mode else 'demo'}"
        )

    def _get_access_token(self) -> str:

        cached_token = django_cache.cache.get(self.token_cache_key)
        if cached_token:
            return cached_token

        credentials = b64encode(
            f"{self.client_id}:{self.client_secret}".encode()
        ).decode()

        response = requests.post(
            self.auth_url,
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "client_credentials",
            },
            timeout=30,
        )
        response.raise_for_status()
        token_data = response.json()

        access_token = token_data["access_token"]
        expires_in = token_data.get("expires_in", 3600)
        django_cache.cache.set(
            self.token_cache_key,
            access_token,
            timeout=max(expires_in - 60, 60),
        )

        return access_token

    @property
    def has_basic_credentials(self) -> bool:
        """Whether the store holds the Merchant ID and API Key, which
        Retrieve order and the transaction calls (refunds, their lookup)
        need. Every one of those calls checks it before sending and fails
        the way it fails when Viva cannot be read: Retrieve order is
        unreadable (503), a refund is refused, a refund lookup finds
        nothing to say. None sends empty credentials or reads as a lost
        answer."""
        return bool(self.merchant_id and self.api_key)

    def _get_basic_auth_header(self) -> str:
        """Basic auth with the Merchant ID and API Key: Retrieve order and
        the transaction calls. A store without them cannot make those calls,
        and is told so, rather than sending empty credentials."""

        if not self.has_basic_credentials:
            raise ImproperlyConfigured(
                "Viva Wallet's Basic credentials are not set for this "
                "tenant: viva_wallet_merchant_id and viva_wallet_api_key."
            )
        credentials = b64encode(
            f"{self.merchant_id}:{self.api_key}".encode()
        ).decode()
        return f"Basic {credentials}"

    @classmethod
    def captured(cls, status: PaymentStatus, data: dict[str, Any]) -> bool:
        """Viva's own ``StatusId`` says it: finished, refunded since, or
        disputed at any stage (``VIVA_MONEY_TAKEN_STATUS_IDS``). The mapped
        status cannot: an open dispute maps to ``PROCESSING``."""
        return data.get("raw_status") in VIVA_MONEY_TAKEN_STATUS_IDS

    def _map_viva_status(self, status_id: str) -> PaymentStatus:
        status_mapping = {
            "F": PaymentStatus.COMPLETED,
            "A": PaymentStatus.PENDING,
            "C": PaymentStatus.COMPLETED,
            "E": PaymentStatus.FAILED,
            "R": PaymentStatus.REFUNDED,
            "X": PaymentStatus.CANCELED,
            "M": PaymentStatus.PROCESSING,
            "MA": PaymentStatus.PROCESSING,
            "MI": PaymentStatus.PROCESSING,
            "ML": PaymentStatus.REFUNDED,
            "MW": PaymentStatus.COMPLETED,
            "MS": PaymentStatus.PROCESSING,
        }
        return status_mapping.get(status_id, PaymentStatus.FAILED)

    def create_checkout_session(
        self, amount: Money, order_id: str, **kwargs
    ) -> tuple[bool, dict[str, Any]]:

        try:
            logger.info(
                "Creating Viva Wallet payment order",
                extra={
                    "amount": str(amount.amount),
                    "currency": str(amount.currency),
                    "order_id": order_id,
                },
            )

            access_token = self._get_access_token()
            viva_amount = round(amount.amount * 100)

            # ``merchantTrns`` is echoed back as ``eventId`` in the
            # hosted-checkout return URL, and the ``/order/viva_return``
            # endpoint uses it to resolve the order during the brief
            # window before the webhook has set ``payment_id`` on the
            # row. We send ``order.uuid`` (unguessable, already the
            # guest-access token) rather than the integer PK so an
            # attacker cannot enumerate IDs to extract the UUID via
            # the return endpoint. The human-readable ``Order #{id}``
            # label is on ``customerTrns`` (which Viva surfaces in the
            # merchant dashboard and customer email), so swapping
            # ``merchantTrns`` to a UUID doesn't hurt ops readability.
            order_uuid = kwargs.get("order_uuid", "")
            payload = {
                "amount": viva_amount,
                "customerTrns": kwargs.get("description", f"Order #{order_id}"),
                "merchantTrns": str(order_uuid)
                if order_uuid
                else str(order_id),
                "sourceCode": self.source_code,
                "currencyCode": 978,
                "disableCash": True,
            }

            customer_email = kwargs.get("customer_email")
            if customer_email:
                payload["customer"] = {"email": customer_email}

            # The payment order stops being payable at the instant the
            # order stops holding its stock. Without it Viva applies its
            # own 30 minute default.
            requested_expiry = kwargs.get("expires_at")
            if requested_expiry is not None:
                timeout = min(
                    timedelta(
                        seconds=math.ceil(
                            (requested_expiry - timezone.now()).total_seconds()
                        )
                    ),
                    self.MAX_PAYMENT_TIMEOUT,
                )
                payload["paymentTimeout"] = int(timeout.total_seconds())

            response = requests.post(
                f"{self.api_url}/checkout/v2/orders",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=30,
            )
            response.raise_for_status()
            data = response.json()

            order_code = data["orderCode"]
            checkout_url = self._checkout_link(str(order_code))

            logger.info(
                "Viva Wallet payment order created",
                extra={
                    "order_code": order_code,
                    "order_id": order_id,
                },
            )

            payment_data = {
                "session_id": str(order_code),
                "checkout_url": checkout_url,
                "status": "created",
                "amount": str(amount.amount),
                "currency": str(amount.currency),
                "provider": "viva_wallet",
            }
            if "paymentTimeout" in payload:
                # Viva starts the clock when it receives the request, so
                # counting from the reply can only be later, never earlier
                # than the link's real end.
                payment_data["expires_at"] = timezone.now() + timedelta(
                    seconds=payload["paymentTimeout"]
                )
            return True, payment_data

        except requests.HTTPError as e:
            error_body = ""
            if e.response is not None:
                try:
                    error_body = e.response.json()
                except Exception:
                    error_body = e.response.text
            logger.exception(
                # `e` is not repeated: the traceback carries it. The Viva
                # error BODY is not in the traceback and is the half that
                # says which of their validations failed.
                "Viva Wallet payment order creation failed: %s",
                error_body,
                extra={"order_id": order_id},
            )
            return False, {
                "error": str(e),
                "viva_error": True,
                "details": error_body,
            }
        except Exception as e:
            logger.exception(
                "Viva Wallet payment order creation failed",
                extra={"order_id": order_id},
            )
            return False, {"error": str(e)}

    def refund_payment(
        self, payment_id: str, amount: Money, *, idempotency_key: str
    ) -> tuple[bool, dict[str, Any]]:
        """Cancel or refund ``amount`` of ``payment_id``.

        The request carries ``amount`` in cents (the field is
        ``required: true`` in Viva's Cancel Transaction spec). An HTTP 2xx
        is not success: Viva reports a refusal in the body as
        ``Success: false`` and a non-zero ``ErrorCode``, so only a body
        with ``Success`` true and ``ErrorCode`` 0 counts, and its
        ``TransactionId`` (the refund transaction) is the refund id.

        ``idempotency_key`` goes out as ``idempotencyKey`` ("idempotent
        behaviour for all calls with the same key", Viva's payment-api.yaml).
        Measured in Viva's demo environment on 2026-12-06: a second call
        with the same key answered the first refund's ``TransactionId``
        and made no second reversal; another key, or none, made a new one.
        Viva replays a refusal under its key too, which is harmless: a
        refused attempt is never called again, and a new request gets a new
        key. How long Viva keeps a key is not documented, so an overdue
        attempt is looked up instead of called again
        (``RefundAttempt.is_overdue``). Viva also refuses a refund above
        what is left on the payment, and the ledger's unique constraint on
        the refund transaction id keeps a refund from being recorded twice.

        Only a request that may have reached Viva has an unknown outcome.
        One that was never sent (the store has no Merchant ID and API Key,
        or no connection was made) carries ``not_sent``: nothing moved on
        this call, which refuses a first attempt; a retry's earlier request
        may still have refunded (``RefundService._unsent_on_resume``).
        """

        if not self.has_basic_credentials:
            logger.warning(
                "Viva Wallet refund not sent: no Merchant ID and API Key",
                extra={"payment_id": payment_id},
            )
            return False, {
                "error": VIVA_REFUND_NEEDS_BASIC_PAIR,
                "not_sent": True,
            }
        authorization = self._get_basic_auth_header()

        refund_amount = amount.amount
        logger.info(
            "Processing Viva Wallet refund",
            extra={"payment_id": payment_id, "amount": str(refund_amount)},
        )
        try:
            response = requests.delete(
                f"{self.transactions_url}/api/transactions/{payment_id}",
                headers={"Authorization": authorization},
                params={
                    "amount": round(refund_amount * 100),
                    "idempotencyKey": idempotency_key,
                },
                timeout=30,
            )
            response.raise_for_status()
            data = response.json()

            if data.get("Success") is not True or data.get("ErrorCode") != 0:
                logger.error(
                    "Viva Wallet refused the refund: ErrorCode=%s "
                    "ErrorText=%s EventId=%s",
                    data.get("ErrorCode"),
                    data.get("ErrorText"),
                    data.get("EventId"),
                    extra={"payment_id": payment_id},
                )
                return False, {
                    "error": data.get("ErrorText")
                    or "Viva Wallet refused the refund.",
                    "viva_error": True,
                    "error_code": data.get("ErrorCode"),
                    "event_id": data.get("EventId"),
                }

            if not data.get("TransactionId"):
                # Accepted, but nothing names the refund: it is booked by
                # its reversal webhook, never under an id made up here.
                logger.error(
                    "Viva Wallet accepted the refund without a TransactionId",
                    extra={"payment_id": payment_id},
                )
                return False, {
                    "error": "Viva Wallet accepted the refund without "
                    "naming it.",
                    "viva_error": True,
                    "outcome_unknown": True,
                }

            refund_data = {
                "refund_id": data.get("TransactionId"),
                "amount": str(refund_amount),
                "payment_id": payment_id,
                "viva_status": "refunded",
            }

            return True, refund_data

        except requests.ConnectTimeout:
            # No connection was made, so the request never left.
            logger.warning(
                "Viva Wallet refund not sent: the connection timed out",
                extra={"payment_id": payment_id},
            )
            return False, {
                "error": "Not sent: Viva Wallet could not be reached.",
                "viva_error": True,
                "not_sent": True,
            }
        except requests.HTTPError as e:
            error_body = ""
            if e.response is not None:
                try:
                    error_body = e.response.json()
                except Exception:
                    error_body = e.response.text
            logger.exception(
                # `e` is not repeated: the traceback carries it. The Viva
                # error BODY is not in the traceback and is the half that
                # says which of their validations failed.
                "Viva Wallet refund failed: %s",
                error_body,
                extra={"payment_id": payment_id},
            )
            return False, {
                "error": str(e),
                "viva_error": True,
                "details": error_body,
                # A 5xx may follow a refund Viva made; a 4xx refused it.
                "outcome_unknown": e.response is None
                or e.response.status_code >= 500,
            }
        except Exception as e:
            logger.exception(
                "Viva Wallet refund failed",
                extra={"payment_id": payment_id},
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
        """The refunds of *amount* Viva holds as children of *payment_id*.

        Cancel Transaction carries no reference, so nothing ties a refund
        to the attempt that asked for it: this lists every transaction of
        the order's codes (``GET /api/transactions/?ordercode=``, Basic
        auth, the same call Viva documents for the ISV API) and keeps those
        whose ``ParentId`` is the payment, of a refund or void
        ``TransactionType.TransactionTypeId`` (this listing nests the type:
        ``{"Name": "CardRefund", "TransactionTypeId": 4}``, unlike Retrieve
        Transaction's flat ``transactionTypeId``; seen on a demo refund
        2026-11-08), for exactly *amount* (a refund's amount is
        signed, so its absolute value is read). ``StatusId`` ``F`` is a
        refund made, ``E`` one that failed; any other status is not a
        decision. ``None`` when Viva could not be read.
        """

        if not self.has_basic_credentials:
            logger.warning(
                "Viva Wallet refund lookup not sent: no Merchant ID and "
                "API Key",
                extra={"payment_id": payment_id},
            )
            return None
        found: dict[str, ProviderRefund] = {}
        try:
            for order_code in sorted(order_viva_codes(order)):
                for row in self._order_transactions(order_code, timeout=30):
                    refund = self._refund_child(row, payment_id, amount)
                    if refund is not None:
                        found[refund.refund_id] = refund
        except Exception:
            logger.exception(
                "Viva Wallet refund lookup failed",
                extra={"payment_id": payment_id},
            )
            return None
        return list(found.values())

    def confirm_refund(
        self, order: Order, payment_id: str, amount: Money, reference: str
    ) -> ProviderRefund | None:
        """The Viva transaction *reference* among the refunds of *amount*
        on *payment_id* (:meth:`find_refunds`): a child of the payment, a
        refund or void, for exactly *amount*, finished or failed. Viva's
        ids are compared without regard to case; the id returned is Viva's
        own spelling, the one its webhook books under."""
        refunds = self.find_refunds(
            order, payment_id, amount, idempotency_key=""
        )
        return next(
            (
                r
                for r in refunds or []
                if r.refund_id.lower() == reference.lower()
            ),
            None,
        )

    @staticmethod
    def _refund_child(
        row: dict[str, Any], payment_id: str, amount: Money
    ) -> ProviderRefund | None:
        """*row* as a refund of *amount* on *payment_id*, or ``None``."""
        if str(row.get("ParentId") or "").lower() != payment_id.lower():
            return None
        transaction_type = row.get("TransactionType") or {}
        if (
            transaction_type.get("TransactionTypeId")
            not in VIVA_REFUND_TRANSACTION_TYPE_IDS
        ):
            return None
        status_id = row.get("StatusId")
        if status_id not in {VIVA_STATUS_FINISHED, VIVA_STATUS_ERROR}:
            return None
        reported = provider_amount(row.get("Amount"))
        if reported is None:
            return None
        moved = abs(reported)
        if moved != amount.amount or not row.get("TransactionId"):
            return None
        return ProviderRefund(
            refund_id=str(row["TransactionId"]),
            amount=Money(moved, amount.currency),
            made=status_id == VIVA_STATUS_FINISHED,
        )

    def get_payment_status(
        self, payment_id: str
    ) -> tuple[PaymentStatus, dict[str, Any]]:

        try:
            logger.info(
                "Getting Viva Wallet payment status",
                extra={"payment_id": payment_id},
            )

            access_token = self._get_access_token()

            response = requests.get(
                # The id can come from a webhook body (a 1797's ParentId):
                # one path segment, whatever it holds.
                f"{self.api_url}/checkout/v2/transactions/"
                f"{quote(payment_id, safe='')}",
                headers={
                    "Authorization": f"Bearer {access_token}",
                },
                timeout=30,
            )
            response.raise_for_status()
            data = response.json()

            status_id = data.get("statusId", "")
            status = self._map_viva_status(status_id)

            # Deliberately excludes Viva's ``cardNumber`` (and any other
            # cardholder fields): nothing downstream consumes them, and
            # keeping card data out of ``status_data`` keeps it out of
            # logs and API responses (PCI/GDPR scope).
            status_data = {
                "payment_id": payment_id,
                "raw_status": status_id,
                "provider": "viva_wallet",
                "amount": data.get("amount"),
                "currency": alpha_currency(data.get("currencyCode")),
                "order_code": data.get("orderCode"),
                "transaction_type_id": data.get("transactionTypeId"),
                "created": data.get("insDate"),
            }

            return status, status_data

        except requests.HTTPError as e:
            error_body = ""
            if e.response is not None:
                try:
                    error_body = e.response.json()
                except Exception:
                    error_body = e.response.text
            logger.exception(
                # `e` is not repeated: the traceback carries it. The Viva
                # error BODY is not in the traceback and is the half that
                # says which of their validations failed.
                "Failed to get Viva Wallet payment status: %s",
                error_body,
                extra={"payment_id": payment_id},
            )
            if e.response is not None and e.response.status_code == 404:
                raise ProviderTransactionUnknownError(payment_id) from e
            raise PaymentStatusUnavailableError(payment_id) from e
        except Exception as e:
            logger.exception(
                "Failed to get Viva Wallet payment status",
                extra={"payment_id": payment_id},
            )
            raise PaymentStatusUnavailableError(payment_id) from e
