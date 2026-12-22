"""What authenticates a Viva event: the source address and the Retrieve
Transaction call, and the readers of an event's transaction.
"""

import ipaddress
import logging
from base64 import b64encode
from decimal import Decimal
from uuid import UUID

import requests

from core.client_ip import client_ip_or_peer
from order.exceptions import (
    PaymentStatusUnavailableError,
    ProviderTransactionUnknownError,
)
from order.payments import viva_settlement
from order.payments.provider import provider_amount
from order.payments.viva_payment_orders import order_viva_codes
from order.payments.viva_provider import VivaWalletPaymentProvider
from order.payments.viva_status_ids import (
    VIVA_REFUND_CLAIMED_TRANSACTION_TYPE_IDS,
    VIVA_REFUND_TRANSACTION_TYPE_IDS,
    VIVA_STATUS_FINISHED,
)
from order.webhooks.unbooked_payment import (
    payment_left_unbooked,
)
from tenant import credentials as tenant_credentials
from tenant.credentials import VivaWalletCredentials

logger = logging.getLogger(__name__)


# Viva Wallet production webhook source IPs (from official docs).
# https://developer.viva.com/webhooks-for-payments/
VIVA_WEBHOOK_IPS_PRODUCTION = [
    ipaddress.ip_network("51.138.37.238/32"),
    ipaddress.ip_network("13.80.70.181/32"),
    ipaddress.ip_network("13.80.71.223/32"),
    ipaddress.ip_network("13.79.28.70/32"),
    ipaddress.ip_network("40.127.253.112/28"),
    ipaddress.ip_network("51.105.129.192/28"),
    ipaddress.ip_network("20.54.89.16/32"),
    ipaddress.ip_network("4.223.76.50/32"),
    ipaddress.ip_network("51.12.157.0/28"),
]


VIVA_WEBHOOK_IPS_DEMO = [
    ipaddress.ip_network("20.50.240.57/32"),
    ipaddress.ip_network("40.74.20.78/32"),
    ipaddress.ip_network("94.70.170.65/32"),
    ipaddress.ip_network("94.70.255.73/32"),
    ipaddress.ip_network("94.70.248.18/32"),
    ipaddress.ip_network("83.235.24.226/32"),
    ipaddress.ip_network("20.13.195.185/32"),
    ipaddress.ip_network("94.70.174.36/32"),
]


def _fetch_verification_key(
    creds: VivaWalletCredentials | None = None,
):

    if creds is None:
        creds = tenant_credentials.viva_wallet_credentials()

    merchant_id = creds["merchant_id"]
    api_key = creds["api_key"]

    if not merchant_id or not api_key:
        logger.error("Viva Wallet merchant_id or api_key not configured")
        return ""

    # Per-tenant: the tenant's own Viva account decides demo vs live.
    live_mode = creds["live_mode"]
    base_url = (
        "https://www.vivapayments.com"
        if live_mode
        else "https://demo.vivapayments.com"
    )

    try:
        credentials = b64encode(f"{merchant_id}:{api_key}".encode()).decode()
        response = requests.get(
            f"{base_url}/api/messages/config/token",
            headers={"Authorization": f"Basic {credentials}"},
            timeout=10,
        )
        response.raise_for_status()
        return response.json().get("Key", "")
    except Exception:
        logger.exception("Failed to fetch Viva Wallet verification key")
        return ""


def _check_source_ip(request) -> tuple[bool, str]:
    """Whether the webhook's source address is in Viva's published range.

    Returns (is_viva_ip, observed_ip), for the log line only: nothing
    is skipped or refused on it. The Retrieve Transaction call in
    ``_process_event_in_tenant`` is the authentication — it needs our
    own OAuth2 credentials and confirms the transaction exists at Viva.

    The address is ``client_ip_or_peer``, the one a caller cannot
    choose. Scanning every ``X-Forwarded-For`` entry for a match would
    report whatever Viva address a caller wrote into the header. It
    stays informational because refusing on it would fail closed the
    day Viva's hardcoded ranges change.

    Caller must already be inside the resolved tenant's
    ``schema_context`` so ``live_mode`` reflects THIS tenant's Viva
    account — there is no platform-wide live/demo mode setting.
    """

    live_mode = tenant_credentials.viva_wallet_credentials()["live_mode"]
    allowed_networks = (
        VIVA_WEBHOOK_IPS_PRODUCTION if live_mode else VIVA_WEBHOOK_IPS_DEMO
    )

    observed = client_ip_or_peer(request)
    try:
        source = ipaddress.ip_address(observed)
    except ValueError:
        return False, observed
    return any(source in network for network in allowed_networks), observed


def _verify_viva_terminal_transaction(
    subject,
    transaction_id,
    expected_statuses,
    event_label,
    *,
    order=None,
    reported=None,
):
    """Verify a failed (1798) Viva event against the Retrieve Transaction
    API before mutating financial state (G0275).

    The webhook endpoint is unauthenticated — there is no HMAC and the
    source-IP check is non-blocking — so the event body must not be trusted
    to flip financial state: a spoofed 1798 could mark an order or a
    gift-card purchase FAILED. Mirroring the 1796 path, we confirm with
    Viva that the transaction genuinely reached the expected terminal
    state. A reversal (1797) is verified by :func:`_verify_viva_reversal`
    instead: its transaction is a refund of its own, not the payment
    reaching a terminal status.

    *subject* is a human label for the thing being mutated ("order 42",
    "gift-card purchase <uuid>") and is used only in the log lines, so this
    guard can be shared by callers that have no order model.

    *order*, when given, additionally requires the verified transaction to
    carry one of THAT order's own Viva order codes. Viva's instruction is
    to confirm a result by the COMBINATION of OrderCode and TransactionId;
    a caller with no order passes nothing and gets the status/amount half
    only.

    *reported* is Retrieve Transaction's answer when the caller read it
    before locking (:func:`_read_event_transaction`).

    Returns the VERIFIED status to proceed with (truthy). Returns ``None``
    (skip, no mutation) when the event carries no ``TransactionId`` or the
    verified status is not one we expect. Raises ``RuntimeError`` (→ 500,
    Viva retries) when verification is UNAVAILABLE — see
    :func:`viva_settlement.retrieve_transaction` — so an unverifiable event can never
    mutate state on a trusted-by-default basis.
    """
    if not transaction_id:
        logger.error(
            "Viva %s event for %s carries no TransactionId — refusing "
            "to mutate payment state without verification",
            event_label,
            subject,
        )
        return None

    verified_status, verified_data = (
        reported
        if reported is not None
        else viva_settlement.retrieve_transaction(transaction_id)
    )

    # Viva's own instruction is to confirm the result with the
    # COMBINATION of OrderCode and TransactionId
    # (developer.viva.com/webhooks-for-payments/transaction-payment-created),
    # then check StatusId and Amount. Without the first half, anyone can
    # post their own real TransactionId against someone else's OrderCode.
    if order is not None and not viva_settlement.transaction_belongs_to_order(
        order, verified_data
    ):
        logger.error(
            "Viva %s event: transaction %s reports order_code %r, which is "
            "not one of %s's issued codes — refusing to mutate state",
            event_label,
            transaction_id,
            verified_data.get("order_code")
            if isinstance(verified_data, dict)
            else None,
            subject,
        )
        return None

    if verified_status not in expected_statuses:
        logger.warning(
            "Viva %s event for %s: transaction %s verified status is "
            "%s, not in %s — skipping (event unverified or premature)",
            event_label,
            subject,
            transaction_id,
            verified_status,
            sorted(expected_statuses),
        )
        return None

    return verified_status


def _verify_viva_reversal(
    subject, transaction_id, order_codes, type_ids, *, reported=None
) -> tuple[Decimal, int] | None:
    """Verify a reversal (1797) of one of *type_ids* and return how much it
    moved and its ``TransactionTypeId``.

    The event's ``TransactionId`` is the REFUND, a transaction of its own
    (``ParentId`` names the payment it reverses). Per Viva's documented
    shape (developer.viva.com/webhooks-for-payments/transaction-reversal-created,
    developer.viva.com/integration-reference/response-codes) that
    transaction has ``StatusId`` ``F`` — ``R`` is the status of the
    ORIGINAL payment — a refund or void ``TransactionTypeId``, and a
    negative amount, because "transactions which reverse previous
    payments will always have a negative amount". Waiting for a
    ``REFUNDED`` status on it is what dropped every 1797 for good.

    Everything is read from Retrieve Transaction, never from the
    unauthenticated body: a spoofed event must not be able to refund an
    order or void a gift card. The transaction must also carry one of
    *order_codes* (OrderCode AND TransactionId, Viva's own instruction),
    or anyone could post their OWN real refund against someone else's
    order.

    Returns the amount as a positive ``Decimal`` with the type id, or ``None``
    (skip, no mutation) for an event that is not a verified reversal of one
    of *order_codes* of a wanted type. Raises ``RuntimeError`` (→ 500, Viva retries) when
    verification is UNAVAILABLE, including a response with no readable
    amount.
    """

    if not transaction_id:
        logger.error(
            "Viva reversal event for %s carries no TransactionId — "
            "refusing to mutate payment state without verification",
            subject,
        )
        return None

    _status, data = (
        reported
        if reported is not None
        else viva_settlement.retrieve_transaction(transaction_id)
    )

    if not viva_settlement.transaction_belongs_to_codes(
        order_codes, data, subject
    ):
        logger.error(
            "Viva reversal event: transaction %s reports order_code %r, "
            "which is not one of %s's issued codes — refusing to mutate "
            "state",
            transaction_id,
            data.get("order_code"),
            subject,
        )
        return None

    status_id = data.get("raw_status")
    type_id = data.get("transaction_type_id")
    if status_id != VIVA_STATUS_FINISHED or type_id not in type_ids:
        logger.warning(
            "Viva reversal event for %s: transaction %s is not a completed "
            "refund (statusId=%r, transactionTypeId=%r) — skipping",
            subject,
            transaction_id,
            status_id,
            type_id,
        )
        return None

    signed_amount = provider_amount(data.get("amount"))
    if signed_amount is None:
        raise RuntimeError(
            f"Viva refund transaction {transaction_id} carries no readable "
            "amount"
        )
    if signed_amount >= 0:
        logger.warning(
            "Viva reversal event for %s: transaction %s has a non-negative "
            "amount, so it reverses nothing — skipping",
            subject,
            transaction_id,
        )
        return None

    return -signed_amount, type_id


def _read_event_transaction(order, event_data, transaction_id):
    """:data:`viva_settlement.EventRead` of an event whose handler verifies
    its own transaction (1798, 1799): Retrieve Transaction, before the
    lock. An event naming none reads nothing; its handler refuses it."""
    if not transaction_id:
        return {}
    return {"reported": viva_settlement.retrieve_transaction(transaction_id)}


def _read_reversal(order, event_data, transaction_id):
    """:data:`viva_settlement.EventRead` of a 1797: the refund, and the
    payment its ``ParentId`` names when the ledger does not hold it yet
    (:func:`_viva_charge_for` books it from this answer).

    ``ParentId`` is the unauthenticated body's, so it is sent to Viva only
    once the refund itself is verified as one of this order's
    (:func:`_verify_viva_reversal` on the answer just read) and it has the
    shape of a Viva transaction id (a GUID). A parent Viva does not know is
    a payment of nobody's: it is not read, and the handler skips the event
    rather than answer 500 for a retry that cannot succeed."""

    read = _read_event_transaction(order, event_data, transaction_id)
    parent_id = str(event_data.get("ParentId") or "")
    if not (
        read
        and _is_viva_transaction_id(parent_id)
        and not viva_settlement.ledger_charge(order, parent_id)
        and not payment_left_unbooked(order, parent_id)
        and _verify_viva_reversal(
            f"order {order.id}",
            transaction_id,
            order_viva_codes(order),
            VIVA_REFUND_TRANSACTION_TYPE_IDS
            | VIVA_REFUND_CLAIMED_TRANSACTION_TYPE_IDS,
            reported=read["reported"],
        )
    ):
        return read
    try:
        read["parent"] = VivaWalletPaymentProvider().get_payment_status(
            parent_id
        )
    except ProviderTransactionUnknownError:
        logger.warning(
            "Viva reversal of order %s names parent %r, which Viva does not "
            "know: skipping",
            order.id,
            parent_id,
        )
    except PaymentStatusUnavailableError as e:
        raise RuntimeError(
            f"Viva payment {parent_id} could not be read for a reversal"
        ) from e
    return read


def _is_viva_transaction_id(value: str) -> bool:
    """Whether *value* has the shape of a Viva transaction id, a GUID
    (Retrieve Transaction: ``transactionId``, ``string <uuid>``)."""
    try:
        UUID(value)
    except ValueError:
        return False
    return True
