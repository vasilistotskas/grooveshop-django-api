"""Viva's payment orders: the links an order is paid through, read,
canceled and listed over the API that takes the store's Merchant ID and API
Key (Basic auth). ``viva_provider`` opens them and refunds what they took.
"""

from __future__ import annotations

import logging
from base64 import b64encode
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import requests
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from order.enum.payment_standing import PaymentStanding
from order.exceptions import (
    PaymentInProgressError,
    PaymentStatusUnavailableError,
)
from order.models.order import Order
from order.payments.provider import (
    LandedCharge,
    LiveCheckoutSession,
    PaymentProvider,
    PaymentReading,
    provider_amount,
)
from order.payments.viva_status_ids import (
    VIVA_MONEY_TAKEN_STATUS_IDS,
    VIVA_STATUS_ERROR,
)
lazy from order.payments import payment_hold

logger = logging.getLogger(__name__)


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


class VivaPaymentOrders(PaymentProvider):
    """The part of the Viva provider that works on payment orders."""

    @classmethod
    def issued_references(cls, order: Order) -> list[str]:
        return order_viva_codes_in_order(order)

    #: Retrieve order's ``StateId``: "0 (Pending) 1 (Expired) 2 (Canceled)
    #: 3 (Paid)" (payment-api.yaml).
    STATE_PENDING: ClassVar[int] = 0
    STATE_PAID: ClassVar[int] = 3
    STATES: ClassVar[frozenset[int]] = frozenset({0, 1, 2, 3})
    #: The zone Viva's offset-less ``ExpirationDate`` is written in.
    TIME_ZONE: ClassVar[ZoneInfo] = ZoneInfo("Europe/Athens")
    #: A read made while a shopper waits for their payment link.
    READ_TIMEOUT_SECONDS: ClassVar[int] = 15

    # Set by the provider from the store's credentials.
    merchant_id: str
    api_key: str
    transactions_url: str
    checkout_url: str

    def _read_timeout(self, code: str) -> float | tuple[float, float]:
        """The timeout of the next call about *code*. Raises
        ``PaymentStatusUnavailableError`` when the step's budget is spent
        (:attr:`budget`): Viva is then not asked, so not read."""
        if self.budget is None:
            return self.READ_TIMEOUT_SECONDS
        timeout = self.budget.timeout(self.READ_TIMEOUT_SECONDS)
        if timeout is None:
            logger.warning("No time left to ask Viva about %s", code)
            raise PaymentStatusUnavailableError(code)
        return timeout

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

    def read_payment(self, order: Order) -> PaymentReading:
        """Both the state and the transactions of each payment order are
        read: a payment that landed, or a bank still deciding one, may show
        in its transactions before it shows in its state."""
        try:
            pending = tuple(
                code
                for code, state in self._readable_payment_orders(order)
                if state["StateId"] == self.STATE_PENDING
            )
        except PaymentInProgressError:
            return PaymentReading(PaymentStanding.IN_PROGRESS)
        if self._payment_may_land(order):
            return PaymentReading(PaymentStanding.IN_PROGRESS)
        if pending:
            return PaymentReading(PaymentStanding.PAYABLE, pending)
        return PaymentReading(PaymentStanding.ENDED)

    def end_payment(
        self, order: Order, payable: tuple[str, ...]
    ) -> PaymentReading:
        """What a cancel does while the code is being paid is not documented
        and was not measured. One of a paid code answers success and changes
        nothing: it still reads Paid (demo, 2026-12-23). So the caller
        cancels no code :meth:`read_payment` found a payment on, and after
        the last success what it reads decides. A refused cancel leaves the
        order in progress. A payment decided later still lands
        (``PaymentReviewService.record_payment_after_cancel``).
        """
        for code in payable:
            if not self._cancel_payment_order(code):
                return PaymentReading(PaymentStanding.IN_PROGRESS)
        return self.read_payment(order)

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
                timeout=self._read_timeout(code),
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
                timeout=self._read_timeout(code),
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
        self, order_code: str, *, timeout: float | tuple[float, float]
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
                code, timeout=self._read_timeout(code)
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
