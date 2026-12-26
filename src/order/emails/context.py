"""What the order email builders share: the keys and statuses other code
reads, the two objects an email can be about that are not a model, and the
reads of an order in the email's language.
"""

from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from django.utils import translation
from django.utils.html import format_html

from order.enum.status import OrderStatus
from order.lifecycle.confirmation import payment_went_through
from order.models import Order
from order.storefront_links import withdrawal_function_url
from pay_way.enum.settlement import PaySettlement
from recommendation.order_email import EmailStrip
from tenant import legal_identity

#: The attribute a confirmation's builder leaves on the order: the strip
#: its mail shows, which the sending task records as an impression once the
#: mail has gone (``suggestion_strip_of``).
STRIP_ATTRIBUTE = "email_suggestion_strip"

#: The key of the email each status change sends. PENDING, PROCESSING and
#: SHIPPED have none: the confirmation and the shipping notification own
#: those moments (``order.tasks.send_order_status_update_email``).
STATUS_EMAIL_KEYS: Mapping[str, str] = {
    OrderStatus.DELIVERED: "order.delivered",
    OrderStatus.COMPLETED: "order.completed",
    OrderStatus.CANCELED: "order.canceled",
    OrderStatus.RETURNED: "order.returned",
    OrderStatus.REFUNDED: "order.status_refunded",
}


#: The statuses whose email invites the shopper to review what arrived.
REVIEW_INVITING_STATUSES = frozenset(
    {OrderStatus.DELIVERED, OrderStatus.COMPLETED}
)

#: The fragment the storefront's product page reads to open the review form.
REVIEW_FORM_FRAGMENT = "#write-review"


class NothingToPreview(Exception):
    """The order has no record this email is about (no refund, no
    receipt, no shipment ...), so there is nothing real to render."""


def withdrawal_and_seller(language: str) -> dict[str, Any]:
    """What the confirmation of any distance contract states beside its
    period: where the withdrawal function is, and who the seller is."""
    url = withdrawal_function_url(language=language)
    return {
        "withdrawal_url": url,
        "withdrawal_link": format_html('<a href="{}">{}</a>', url, url),
        "seller_lines": legal_identity.identity_lines(
            legal_identity.merchant_legal_identity()
        ),
    }


@dataclass(frozen=True, slots=True)
class OrderDispute:
    """What a dispute email is about: the order, the provider's dispute
    and the provider that raised it."""

    order: Order
    dispute_id: str
    provider_code: str


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------


def pays_online(order: Order) -> bool:
    pay_way = order.pay_way
    return bool(
        pay_way and PaySettlement(pay_way.settlement) == PaySettlement.ONLINE
    )


def is_paid_online(order: Order) -> bool:
    """Whether the order's online payment has been captured: the line
    between the "payment confirmed" and the "order received" email."""
    return pays_online(order) and payment_went_through(order)


def confirmation_type(order: Order) -> str:
    """The key of the confirmation *order* is sent."""
    return (
        "order.payment_confirmed" if is_paid_online(order) else "order.received"
    )


# The translated rows an order email prints through the order:
# ``{{ order.country }}``, the region, the pay way's name, its payment
# instructions and its confirmation note.
_TRANSLATED_RELATIONS = ("pay_way", "country", "region")


@contextmanager
def email_language(order: Order, language: str) -> Generator[None]:
    """Build one email in *language*, the order's translated rows included.

    parler fixes a model instance's language when it is loaded, so a pay
    way or country the sending task loaded before it chose the email's
    language printed its name and instructions in the worker's language
    (an English email showed the Greek payment instructions). Every
    builder enters through here, so how a caller loaded the order no
    longer decides the language of what the email says.
    """
    with translation.override(language):
        for name in _TRANSLATED_RELATIONS:
            related = getattr(order, name, None)
            if related is not None:
                related.set_current_language(language)
        yield


def is_sample(order: Order) -> bool:
    """Whether *order* is a preview sample: never saved, so there is
    nothing to query for it."""
    return order._state.adding


def order_lines(order: Order):
    """The order's lines, read NOW, in the active language.

    The builders call this under ``translation.override``. parler fixes a
    model instance's language when it is created, so lines (and their
    products) a task loaded before the override named every product in the
    worker's language, whatever language the customer's email is in. A
    query made here is created in the email's language; the translations
    are prefetched, so it costs two queries, not one per line. A sample
    carries its own lines.
    """
    if is_sample(order):
        return vars(order)["sample_items"]
    return order.items.select_related("product").prefetch_related(
        "product__translations"
    )


def suggestion_strip_of(order: Order) -> EmailStrip | None:
    """The suggestions the confirmation mail built for *order* showed."""
    return getattr(order, STRIP_ATTRIBUTE, None)
