"""The contract of one email type.

An :class:`EmailType` is everything the pipeline needs to know about one
kind of email: who it is for, whether it is switchable, what gates it, the
templates, the subject, and the two callbacks that read the domain (build
the context, find the recipients). The domain app owns both callbacks, next
to the data they read, so ``emails`` imports no domain app.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from string import Formatter
from typing import Any
from uuid import UUID

from django.core.exceptions import ImproperlyConfigured
from django_stubs_ext import StrOrPromise

from emails.gates import Gate
from emails.recipients import Recipient
from emails.status import Status
lazy from emails.models import EmailLog
lazy from emails.transport import Attachment

#: ``order.shipped``: lower-case ASCII words joined by dots. It is also the
#: ``EmailSwitch`` and ``EmailOptOut`` key (64 characters), the provider tag
#: (dots become dashes) and, with dots as dashes, the default ``List-ID``.
KEY_PATTERN = re.compile(r"[a-z0-9_]+(\.[a-z0-9_]+)*")
KEY_MAX_LENGTH = 64
#: The longest subject that goes out (and that the log records).
SUBJECT_MAX_LENGTH = 200


def subject_fields(template: str) -> frozenset[str]:
    """The names a subject template substitutes.

    Only bare identifiers qualify: no attribute or index access, no
    conversion, no format spec. A subject is a gettext msgid, so its
    translation can be edited outside the code (the .po, the Rosetta
    overlay); this is what keeps an edit from reaching into objects.
    Raises ``ValueError`` for anything else, malformed braces included.
    """
    names = set()
    for _literal, name, spec, conversion in Formatter().parse(template):
        if name is None:
            continue
        if not name.isidentifier() or spec or conversion:
            raise ValueError(f"{{{name}}} is not a plain named field")
        names.add(name)
    return frozenset(names)


class Audience(StrEnum):
    CUSTOMER = "customer"
    STORE_STAFF = "store_staff"
    PLATFORM_OPERATOR = "platform_operator"


class Kind(StrEnum):
    TRANSACTIONAL = "transactional"
    MARKETING = "marketing"


class MarketingBasis(StrEnum):
    """What allows a store to send a marketing type (Law 3471/2006 art. 11).

    It decides what a buyer's refusal at the checkout or the sign-up covers:
    the mail they never asked for (``emails.models.MARKETING_WITHOUT_CONSENT``),
    never the mail they did.
    """

    #: The recipient asked for this very mail.
    CONSENT = "consent"
    #: Art. 11(3): a customer may be written to about similar products
    #: without being asked first, as long as they can refuse. The pipeline
    #: sends it only to who has bought (``emails.customers``).
    EXISTING_CUSTOMER = "existing_customer"


class Owner(StrEnum):
    """Which admin lists the type, and from which schema it is sent."""

    STORE = "store"
    PLATFORM = "platform"


@dataclass(frozen=True, slots=True)
class RenderEnv:
    """What a context builder may depend on besides the object."""

    language: str
    recipient: Recipient
    is_preview: bool = False
    #: The files the message travels with, for a body that names them.
    attachments: Sequence[Attachment] = ()
    #: Staff asked for a mail that was due before: its body says so.
    again: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class EmailType:
    #: ``order.shipped``; see :data:`KEY_PATTERN`.
    key: str
    title: StrOrPromise
    description: StrOrPromise
    #: Admin grouping ("orders", "shipping", "account", "team", ...).
    area: str
    audience: Audience
    kind: Kind
    #: Stated by every marketing type, and by no other.
    basis: MarketingBasis | None = None
    #: Marketing whose consent is a topic subscription: its unsubscribe ends
    #: that subscription (``Recipient.subscription``) and records no opt-out
    #: of the type, and the topics are its switches on the account page.
    by_topic: bool = False
    owner: Owner = Owner.STORE
    #: Legally or functionally required: never switchable, no opt-out.
    required: bool = False
    #: ``emails/order/order_shipped``: ``.html`` and ``.txt`` beside it.
    templates: str
    #: A ``gettext_noop`` msgid, formatted with the context's named values.
    subject: str
    #: The ONE reader of the domain for send and preview alike.
    build_context: Callable[[Any, RenderEnv], Mapping[str, object]]
    #: What the preview renders: an object graph that is never saved. It may
    #: hold saved rows of the store (the checkout reminder's products).
    sample: Callable[[RenderEnv], Any]
    recipients: Callable[[Any], Sequence[Recipient]]
    #: Every gate must be open for the type to be sent.
    gates: tuple[Gate, ...] = ()
    #: Where replies go when that is not the store's contact address: a
    #: store's mail to its own staff about a submission is answered to the
    #: person who made it. Returns validated bare addresses.
    reply_to: Callable[[Any], Sequence[str]] | None = None
    #: The marketing type that an unsubscribe from this mail opts out of, for a
    #: mail that is no marketing itself: one that tells of the consent to that
    #: type. Its one-click unsubscribe is then that type's.
    unsubscribes_from: str = ""
    #: Called with the log row and its new status (``BOUNCED``, a permanent
    #: bounce, ``PROVIDER_SUPPRESSED``, an address on the provider's list,
    #: ``FAILED``, a mail it took and could not send, or ``COMPLAINED``) when the provider reports one about a mail
    #: of this type, in the event's transaction: what it means for the
    #: domain's own rows (a campaign's subscription ends).
    on_refusal: Callable[[EmailLog, Status], None] | None = None
    #: Called with the log row when the provider reports that the recipient's
    #: server took the mail, in the event's transaction.
    on_delivered: Callable[[EmailLog], None] | None = None
    #: Called with the uuid of the mail's log row when its own unsubscribe is
    #: used, in that transaction (a ``by_topic`` type).
    on_unsubscribe: Callable[[UUID], None] | None = None
    #: Whether a request with the mail of this ``QUEUED`` log row may have
    #: reached the provider though its answer is not known. An event about it
    #: is then applied (``emails.events.process``). None for a type whose row
    #: is ``QUEUED`` only until its own send answers.
    may_have_left: Callable[[EmailLog], bool] | None = None
    #: RFC 2919 list label; the key with dashes for dots when omitted.
    list_id: str = field(default="")
    #: The recipients are the store's own inboxes (the addresses its
    #: ``Tenant`` row names, ``emails.recipients.STORE_INBOX_FIELDS``), not a
    #: person the mail is about. A skip of such a mail because the inbox is
    #: suppressed is the store losing its own alerts, so it is reported to
    #: the store (``emails.inboxes``) instead of only logged.
    to_store_inboxes: bool = False

    def __post_init__(self) -> None:
        problems = []
        if not (
            KEY_PATTERN.fullmatch(self.key) and len(self.key) <= KEY_MAX_LENGTH
        ):
            problems.append(
                f"the key must match {KEY_PATTERN.pattern} and be at most "
                f"{KEY_MAX_LENGTH} characters"
            )
        if self.required and self.kind is Kind.MARKETING:
            problems.append("marketing mail cannot be required")
        if self.kind is Kind.MARKETING and self.basis is None:
            problems.append(
                "marketing mail states its basis (MarketingBasis): the "
                "recipient's consent, or the rule for existing customers"
            )
        if self.kind is not Kind.MARKETING and self.basis is not None:
            problems.append("only marketing mail has a basis")
        if self.by_topic and (
            self.basis is not MarketingBasis.CONSENT
            or self.audience is not Audience.CUSTOMER
        ):
            problems.append(
                "only marketing a customer consented to is sent by topic"
            )
        if self.unsubscribes_from and (
            self.kind is Kind.MARKETING
            or self.audience is not Audience.CUSTOMER
        ):
            problems.append(
                "only mail to customers that is not marketing itself names the "
                "type its unsubscribe opts out of"
            )
        if self.owner is Owner.PLATFORM and self.audience is Audience.CUSTOMER:
            problems.append("a platform type cannot be sent to customers")
        if self.to_store_inboxes and (
            self.owner is not Owner.STORE
            or self.audience is not Audience.STORE_STAFF
        ):
            problems.append(
                "only a store's mail to its own staff goes to its inboxes"
            )
        try:
            subject_fields(self.subject)
        except ValueError as error:
            problems.append(f"the subject is invalid: {error}")
        if problems:
            raise ImproperlyConfigured(
                f"Email type {self.key!r}: {'; '.join(problems)}."
            )
        if not self.list_id:
            object.__setattr__(self, "list_id", self.key.replace(".", "-"))

    @property
    def switchable(self) -> bool:
        """Whether a store may turn the type off."""
        return not self.required

    @property
    def opt_out_applies(self) -> bool:
        """Whether a recipient may opt out of it."""
        return self.kind is Kind.MARKETING
