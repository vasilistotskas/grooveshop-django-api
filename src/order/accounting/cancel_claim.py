"""One act at a time on what an order holds at AADE: canceling a document,
sending a credit or a return receipt, settling a canceled order's receipt,
putting a sale back.

Each act that calls AADE takes a claim (``cache.lock``,
``MYDATA_SETTLE_CLAIM_SECONDS``) and holds it across the call, with no row
locked meanwhile. Putting a sale back (``order.lifecycle.kept_goods``) calls
nobody: it holds the order's row and only asks whether a claim is taken
(:func:`under_way`). The two exclude each other because :func:`take` waits for
that row before anything is read: an act that took its claim first is seen by
the step, and one that comes later reads what the step committed.
"""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings
from django.core import cache as django_cache
from django.db import transaction
from redis.exceptions import LockError
from redis.lock import Lock

from order.models.invoice import Invoice
from order.models.order import Order
from order.models.retail_credit import RetailCredit

logger = logging.getLogger(__name__)


def receipt_claim(order_id: int) -> Lock:
    """The claim on the receipt of an order: its cancel, its settle and the
    send of a return receipt that names it."""
    return _claim(f"mydata:settle_canceled_receipt:{order_id}")


def document_claim(document: Any) -> Lock:
    """The claim on canceling *document*, and on sending a credit. A receipt has its order's
    (:func:`receipt_claim`), every other document its own, by kind and id."""
    if isinstance(document, Invoice):
        return receipt_claim(document.order_id)
    return _claim(f"mydata:cancel:{document._meta.model_name}:{document.pk}")


def _claim(key: str) -> Lock:
    return django_cache.cache.lock(
        key, timeout=settings.MYDATA_SETTLE_CLAIM_SECONDS
    )


def take(claim: Lock, order_id: int) -> bool:
    """Take *claim* on a document of order *order_id*, or return ``False``
    when another act holds it. Read the document after this, never before."""
    if not claim.acquire():
        return False
    try:
        with transaction.atomic():
            Order.objects.select_for_update().filter(pk=order_id).values_list(
                "pk"
            ).first()
    except BaseException:
        claim.release()
        raise
    return True


def give_up(claim: Lock) -> None:
    """Release *claim*. One that ran out is another act's by now, and left
    alone."""
    try:
        claim.release()
    except LockError:
        logger.warning("An act on a myDATA document outlasted its claim")


def under_way(order_id: int, credit_documents: Any) -> bool:
    """Whether one of the acts runs now on the receipt of order *order_id* or
    on one of its *credit_documents*. The caller holds the order's row, and reads
    the documents it decides by after this."""
    return receipt_claim(order_id).locked() or any(
        document_claim(credit).locked() for credit in credit_documents
    )


def replaced_receipt(document: Any) -> Invoice | None:
    """The receipt whose place another one took
    (``Invoice.superseded_at``), when canceling *document* would bring it back
    or takes away what is left of it: the receipt itself, or a credit of it."""
    match document:
        case Invoice():
            receipt = document
        case RetailCredit():
            receipt = document.invoice
        case _:
            return None
    return receipt if receipt.superseded_at is not None else None


__all__ = [
    "document_claim",
    "give_up",
    "receipt_claim",
    "replaced_receipt",
    "take",
    "under_way",
]
