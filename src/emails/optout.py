"""Opting out of marketing mail.

A recipient is identified by a keyed hash of their address, never by the
address, so the opt-out list holds none. Only marketing types honour a row:
a receipt or a security mail is not something a person can decline.

The unsubscribe link carries a signed token naming the owning schema, the
address hash and the type (or ``*`` for every marketing type), and for a
``by_topic`` type the subscription the mail went to. It is signed
under a salt of its own, so it cannot be replayed as another kind of token,
and it names the schema because ``SECRET_KEY`` is global: a token minted for
one store must not verify on another's host.

Two URLs carry that one token. :func:`unsubscribe_url` is the API endpoint
named in the RFC 8058 ``List-Unsubscribe`` header, which a mailbox provider
POSTs. :func:`confirm_url` is the storefront page a person reaches from a
link in a mail body: it shows a button that POSTs the same token, because a
link scanner that follows a body link must not opt anyone out.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import connection, transaction

from core.utils.email import fold_mailbox
from core.utils.tenant_urls import (
    get_tenant_api_base_url,
    get_tenant_frontend_url,
)
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    NEWSLETTER_BY_PURCHASES,
    EmailOptOut,
)
from emails.recipients import Recipient, TopicSubscription
from emails.registry import UnknownEmailType, registry
from emails.types import EmailType, MarketingBasis

TOKEN_SALT = "emails.optout"
#: A link in a mail that sits in an inbox for months must still work
#: (RFC 8058 one-click), while a leaked token stays bounded.
TOKEN_MAX_AGE = timedelta(days=365)
#: The unsubscribe endpoint, on the API host: it has no storefront proxy.
UNSUBSCRIBE_PATH = "/api/v1/emails/unsubscribe"
#: The storefront page that confirms by button and POSTs to the endpoint.
CONFIRM_PATH = "/email/unsubscribe"


class InvalidToken(Exception):
    """The token is forged, expired, for another store or for a type that
    no longer takes opt-outs."""


def address_hash(address: str) -> str:
    """HMAC-SHA256 of the address's mailbox (``fold_mailbox``) under
    ``EMAIL_HASH_KEY``."""
    return hmac.new(
        settings.EMAIL_HASH_KEY.encode(),
        fold_mailbox(address.strip()).encode(),
        hashlib.sha256,
    ).hexdigest()


#: The ``EmailOptOut.type_key`` values that stop choosing an address for a
#: newsletter campaign by its purchases, unless ``NEWSLETTER_BY_PURCHASES``
#: is in ``except_types``.
CHOSEN_BY_PURCHASES_KEYS = frozenset(
    {
        NEWSLETTER_BY_PURCHASES,
        MARKETING_WITHOUT_CONSENT,
        EVERY_MARKETING_TYPE,
    }
)


def _takes_opt_out(type_key: str) -> bool:
    return (
        type_key in CHOSEN_BY_PURCHASES_KEYS
        or registry.get(type_key).opt_out_applies
    )


def topic_types() -> tuple[EmailType, ...]:
    """The types sent by topic (``EmailType.by_topic``)."""
    return tuple(each for each in registry.all_types() if each.by_topic)


def sent_without_consent(email_type: EmailType) -> bool:
    """Whether ``MARKETING_WITHOUT_CONSENT`` covers the type."""
    return email_type.basis is MarketingBasis.EXISTING_CUSTOMER


def covering_keys(email_type: EmailType) -> frozenset[str]:
    """The ``EmailOptOut.type_key`` values that cover *email_type*: its own,
    ``*`` and, for a type sent without consent, the scope of those. Empty
    for a type that takes no opt-out. Whether a row of such a key stops the
    type is :func:`stops`'s to say."""
    if not email_type.opt_out_applies:
        return frozenset()
    keys = {email_type.key, EVERY_MARKETING_TYPE}
    if sent_without_consent(email_type):
        keys.add(MARKETING_WITHOUT_CONSENT)
    return frozenset(keys)


def stops(row: EmailOptOut, email_type: EmailType) -> bool:
    """Whether *row* stops *email_type*: it covers the type and the person
    did not turn the type back on since."""
    return (
        row.type_key in covering_keys(email_type)
        and email_type.key not in row.except_types
    )


def _declined(
    address: str, email_type: EmailType, keys: frozenset[str]
) -> bool:
    """Whether a row of *address* with one of *keys* stops the type."""
    return bool(keys) and any(
        stops(row, email_type)
        for row in EmailOptOut.objects.filter(
            address_hash=address_hash(address), type_key__in=keys
        )
    )


def is_opted_out(address: str, email_type: EmailType) -> bool:
    """Whether *address* declined this type, by itself or with others. Never
    true for a type that takes no opt-out."""
    return _declined(address, email_type, covering_keys(email_type))


def declined_among(hashes: Iterable[str], email_type: EmailType) -> set[str]:
    """:func:`is_opted_out` for many addresses, by their hashes: the ones
    that declined the type."""
    return {
        row.address_hash
        for row in EmailOptOut.objects.filter(
            address_hash__in=list(hashes),
            type_key__in=covering_keys(email_type),
        )
        if stops(row, email_type)
    }


def stops_choosing_by_purchases(row: EmailOptOut) -> bool:
    """Whether *row* stops choosing the address for a newsletter campaign by
    its purchases: its own objection, or a wider refusal unless the person
    turned this back on since."""
    return (
        row.type_key in CHOSEN_BY_PURCHASES_KEYS
        and NEWSLETTER_BY_PURCHASES not in row.except_types
    )


def is_choosing_by_purchases_refused(address: str) -> bool:
    """Whether *address* objected to being chosen for a newsletter campaign
    by its purchases."""
    return any(
        stops_choosing_by_purchases(row)
        for row in EmailOptOut.objects.filter(
            address_hash=address_hash(address),
            type_key__in=CHOSEN_BY_PURCHASES_KEYS,
        )
    )


def refused_choosing_by_purchases(hashes: Iterable[str]) -> set[str]:
    """The addresses, by their hashes, that objected to being chosen for a
    newsletter campaign by their purchases: that alone
    (``NEWSLETTER_BY_PURCHASES``), marketing they did not ask for
    (``MARKETING_WITHOUT_CONSENT``), or all marketing
    (``EVERY_MARKETING_TYPE``), unless turned back on in their preferences.
    A type turned back on since, such as a newsletter subscribed to again,
    is that type's alone."""
    return {
        row.address_hash
        for row in EmailOptOut.objects.filter(
            address_hash__in=list(hashes),
            type_key__in=CHOSEN_BY_PURCHASES_KEYS,
        )
        if stops_choosing_by_purchases(row)
    }


def is_consent_withdrawn(address: str, email_type: EmailType) -> bool:
    """:func:`is_opted_out` for an address that asked for this very mail:
    refusing the mail sent without consent says nothing about it."""
    return _declined(
        address,
        email_type,
        covering_keys(email_type) - {MARKETING_WITHOUT_CONSENT},
    )


def is_declined_by(recipient: Recipient, email_type: EmailType) -> bool:
    """Whether an opt-out keeps the mail from *recipient*."""
    if recipient.consented:
        return is_consent_withdrawn(recipient.address, email_type)
    return is_opted_out(recipient.address, email_type)


@transaction.atomic
def _record(
    hashed: str, type_key: str, source: EmailOptOut.Source
) -> EmailOptOut:
    """The row that stops all of *type_key*. One that let some types through
    is replaced: declining again is a new choice, with a date and a source of
    its own, and it covers those types too. So is a repeated "stop all": a
    confirmation link sent between the two must not count as the later
    choice."""
    rows = EmailOptOut.objects.select_for_update()
    choice = {
        "address_hash": hashed,
        "type_key": type_key,
        "defaults": {"source": source},
    }
    row, created = rows.get_or_create(**choice)
    if row.except_types or (not created and type_key == EVERY_MARKETING_TYPE):
        row.delete()
        row, _created = rows.get_or_create(**choice)
    return row


def opt_out(
    address: str, type_key: str, *, source: EmailOptOut.Source
) -> EmailOptOut:
    """Record the opt-out. Raises ``UnknownEmailType`` for an unknown type
    and ``ValueError`` for one that takes no opt-out."""
    return opt_out_hashed(address_hash(address), type_key, source=source)


def opt_out_hashed(
    hashed: str, type_key: str, *, source: EmailOptOut.Source
) -> EmailOptOut:
    """:func:`opt_out` for a caller that holds the address hash only, such
    as the claims of a token."""
    if not _takes_opt_out(type_key) or type_key in {
        each.key for each in topic_types()
    }:
        raise ValueError(f"Email type {type_key!r} takes no opt-out.")
    return _record(hashed, type_key, source)


def _account_pk(address: str) -> int | None:
    """The pk of the account that owns *address*, or None for a guest."""
    return (
        get_user_model()
        .objects.filter(email__same_mailbox=address.strip())
        .values_list("pk", flat=True)
        .first()
    )


def make_token(
    address: str,
    type_key: str,
    *,
    subscription: TopicSubscription | None = None,
) -> str:
    """Sign the schema, the address hash and the type; for an account's
    address also its pk (``a``), because the hash cannot be turned back
    into an account and the address must not travel in a URL; for a
    ``by_topic`` mail its subscription (``s``), topic (``tp``) and the mail
    itself (``m``)."""
    payload = {
        "schema": connection.schema_name,
        "h": address_hash(address),
        "t": type_key,
    }
    account_pk = _account_pk(address)
    if account_pk is not None:
        payload["a"] = account_pk
    if subscription is not None:
        payload["s"] = str(subscription.uuid)
        payload["tp"] = subscription.topic_id
        if subscription.mail_uuid is not None:
            payload["m"] = str(subscription.mail_uuid)
    return signing.dumps(payload, salt=TOKEN_SALT)


def _token_for(recipient: Recipient, email_type: EmailType) -> str:
    return make_token(
        recipient.address,
        email_type.key,
        subscription=recipient.subscription,
    )


def unsubscribe_url(recipient: Recipient, email_type: EmailType) -> str:
    return (
        f"{get_tenant_api_base_url()}{UNSUBSCRIBE_PATH}/"
        f"{_token_for(recipient, email_type)}"
    )


def confirm_url_for_token(token: str, *, language: str) -> str:
    """The storefront confirm page for an existing *token*."""
    return get_tenant_frontend_url(f"{CONFIRM_PATH}/{token}", language=language)


def confirm_url(
    recipient: Recipient, email_type: EmailType, *, language: str
) -> str:
    """The storefront confirm page for a link in a mail body, in the
    language the mail is rendered in."""
    return confirm_url_for_token(
        _token_for(recipient, email_type), language=language
    )


@dataclass(frozen=True, slots=True)
class TokenClaims:
    address_hash: str
    type_key: str
    #: The account the address belonged to when the mail was sent; None
    #: for a guest.
    account_pk: int | None = None
    #: The subscription a ``by_topic`` mail went to; None for every other
    #: type, and for a test send, which belongs to no subscription.
    subscription: TopicSubscription | None = None


def read_token(token: str) -> TokenClaims:
    """What a token carries. Raises :class:`InvalidToken`."""
    try:
        claims = signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
        if claims["schema"] != connection.schema_name:
            raise InvalidToken("The token was minted for another store.")
        if not _takes_opt_out(claims["t"]):
            raise InvalidToken("The type takes no opt-out.")
    except (signing.BadSignature, KeyError, UnknownEmailType) as error:
        raise InvalidToken(str(error)) from error
    return TokenClaims(
        address_hash=claims["h"],
        type_key=claims["t"],
        account_pk=claims.get("a"),
        subscription=(
            TopicSubscription(
                UUID(claims["s"]),
                claims["tp"],
                UUID(claims["m"]) if "m" in claims else None,
            )
            if "s" in claims
            else None
        ),
    )


def tell_type(claims: TokenClaims) -> None:
    """Let the mail's type note which of its mails an unsubscribe came from
    (``EmailType.on_unsubscribe``), in the caller's transaction."""
    if claims.subscription is None or claims.subscription.mail_uuid is None:
        return
    email_type = registry.get(claims.type_key)
    if email_type.on_unsubscribe is not None:
        email_type.on_unsubscribe(claims.subscription.mail_uuid)
