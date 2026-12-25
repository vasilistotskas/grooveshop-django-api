"""Viva Wallet, over the current tenant's own account."""

from __future__ import annotations

import logging
import math
from base64 import b64encode
from datetime import timedelta
from typing import Any, ClassVar
from urllib.parse import quote

import requests
from django.core import cache as django_cache
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from order.enum.dispute import DisputeReading
from order.enum.status import PaymentStatus
from order.exceptions import (
    PaymentStatusUnavailableError,
    ProviderTransactionUnknownError,
)
from order.models.order import Order
from order.payments.provider import (
    ProviderRefund,
    alpha_currency,
    provider_amount,
)
from order.payments.viva_payment_orders import (
    VivaPaymentOrders,
    order_viva_codes,
)
from order.payments.viva_status_ids import (
    VIVA_MONEY_TAKEN_STATUS_IDS,
    VIVA_REFUND_TRANSACTION_TYPE_IDS,
    VIVA_STATUS_ERROR,
    VIVA_STATUS_FINISHED,
    dispute_reading,
)
from tenant import credentials as tenant_credentials

logger = logging.getLogger(__name__)


# Why a Viva refund was refused before anything was sent (the order's
# history shows it to staff).
VIVA_REFUND_NEEDS_BASIC_PAIR = (
    "Not sent: this store's Viva Wallet Merchant ID and API Key are "
    "missing. Add them to the store's Viva Wallet settings, then refund "
    "again."
)


class VivaWalletPaymentProvider(VivaPaymentOrders):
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
        may still have refunded (``RefundPayout._unsent_on_resume``).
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

    def read_disputes(self, payment_id: str) -> dict[str, DisputeReading]:
        """Viva shows a dispute as the payment's own status, so the payment's
        id is the dispute's."""
        _status, data = self.get_payment_status(payment_id)
        reading = dispute_reading(data["raw_status"])
        return {} if reading is DisputeReading.NONE else {payment_id: reading}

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
