"""Who an email goes to, and in which language.

A resolver (``EmailType.recipients``) returns :class:`Recipient` rows and
states each one's language, so the pipeline never guesses it: a customer
reads the language their order or account recorded, the store's own staff
the store's, the platform's operators the platform's
(``docs/order/emails-and-notifications.md`` section 6.2).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from django.conf import settings

from core.utils.i18n import get_order_language, store_language
from tenant.membership import bound_tenant

#: The ``Tenant`` fields that name the store's own inboxes, in the order its
#: staff mail goes to them: the address the store's alerts reach.
STORE_INBOX_FIELDS = ("contact_email", "owner_email")


@dataclass(frozen=True, slots=True)
class TopicSubscription:
    """The subscription a ``by_topic`` mail is sent for. Its topic travels too:
    the row can be merged into another of the same mailbox and topic
    (``claim_guest_subscriptions``), and the old link must still end it."""

    uuid: UUID
    topic_id: int
    #: The uuid of the mail's own ``EmailLog`` row: which of the topic's mails
    #: an unsubscribe came from (``EmailType.on_unsubscribe``). None in a link
    #: sent before it was carried.
    mail_uuid: UUID | None = None


@dataclass(frozen=True, slots=True)
class Recipient:
    address: str
    language: str
    #: The recipient asked for this very mail, although its type is one a
    #: store may send unasked (a guest who ticked the checkout's reminder
    #: box): refusing the mail sent without consent does not cover it.
    consented: bool = False
    #: Set by the sender of a ``by_topic`` type, and by no other.
    subscription: TopicSubscription | None = None


def customer_of(obj: Any) -> Recipient:
    """The customer an order or an account row names.

    Anything with an ``email`` and a ``language_code``: an ``Order`` (its
    own language, else its account's) or a ``UserAccount``. Both fall back
    to the store's language, never to the worker's.
    """
    return Recipient(
        address=obj.email,
        language=get_order_language(obj),
    )


def store_operator_addresses() -> list[str]:
    """The bound store's own operator addresses: ``Tenant.contact_email``
    then ``Tenant.owner_email``, deduped, and ``[]`` for a store with
    neither. There is no platform fallback: ``store_operators`` skips the
    mail instead."""
    tenant = bound_tenant()
    return list(
        dict.fromkeys(
            address
            for field in STORE_INBOX_FIELDS
            if (address := getattr(tenant, field, ""))
        )
    )


def store_operators() -> list[Recipient]:
    """The bound store's contact and owner addresses, in the store's
    language. Empty when the store has neither: the work is then skipped
    and reported, never sent to the platform's addresses."""
    language = store_language()
    return [
        Recipient(address=address, language=language)
        for address in store_operator_addresses()
    ]


def platform_operators() -> list[Recipient]:
    """``settings.ADMINS`` in the platform's language, for the types only
    the platform's operators read."""
    return [
        Recipient(address=str(address), language=settings.LANGUAGE_CODE)
        for address in settings.ADMINS
    ]
