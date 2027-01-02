"""The provider contract: what a payment service provider can do, and the
values its calls return.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar, Protocol

import moneyed
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from order.enum.dispute import DisputeReading
from order.enum.payment_standing import PaymentStanding
from order.enum.status import PaymentStatus
from order.models.order import Order
from order.models.order import Order as OrderModel
from order.payments.call_budget import CallBudget
lazy from order.payments import payment_hold
lazy from order.payments.payment_binding import PaymentPurpose

#: The ``metadata`` key a Stripe refund carries the refund attempt's
#: idempotency key under, so a refund whose answer was lost can be found
#: again (:meth:`StripePaymentProvider.find_refunds`).
REFUND_ATTEMPT_METADATA_KEY = "refund_attempt"


@dataclass(frozen=True, slots=True)
class ProviderRefund:
    """A refund as the provider reports it, found by
    :meth:`PaymentProvider.find_refunds`.

    ``made`` says whether the money went back (``True``) or the provider
    reports the refund failed or was cancelled (``False``)."""

    refund_id: str
    amount: Money
    made: bool


@dataclass(frozen=True, slots=True)
class LandedCharge:
    """A payment Viva lists as having taken money on one of an order's
    payment orders (:meth:`VivaWalletPaymentProvider.landed_charges`)."""

    order_code: str
    transaction_id: str
    #: Viva's ``StatusId`` for it now: ``F`` finished, or refunded or
    #: disputed since (``VIVA_MONEY_TAKEN_STATUS_IDS``).
    status_id: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class LiveCheckoutSession:
    """A hosted payment session of an order that can still be paid: the
    link a new request for one gets back (``live_checkout_session``)."""

    session_id: str
    checkout_url: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PaymentReading:
    """An unpaid order's payment as its provider reports it now
    (:meth:`PaymentProvider.read_payment`)."""

    standing: PaymentStanding
    #: The provider's references of what can still be paid, when ``PAYABLE``:
    #: what :meth:`PaymentProvider.end_payment` ends.
    payable: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OpenPayment:
    """What an order records as its payment, read before a provider call:
    the state, the pay way, the client-confirmed payment (``payment_id``) and
    the hosted session (``recorded_checkout_session``).

    Every write of a newly opened hosted session
    (``create_checkout_session``) goes through :meth:`lock_unchanged`, so an
    order has one payable instrument: a request that finds another opened,
    paid or canceled since it read the order records nothing (#643). Nor does
    one that finds another pay way: staff changed it meanwhile
    (``order.lifecycle.pay_way_change``), and a link opened now would be a
    second way to pay.
    """

    status: str
    payment_status: str
    pay_way_id: int | None
    payment_id: str
    checkout_session: str | None

    @property
    def opened(self) -> bool:
        """Whether a payment was ever opened: without one there is no link
        or intent anybody could pay."""
        return bool(self.payment_id or self.checkout_session)

    @classmethod
    def of(
        cls, order: Order, provider: PaymentProvider | type[PaymentProvider]
    ) -> OpenPayment:
        return cls(
            status=order.status,
            payment_status=order.payment_status,
            pay_way_id=order.pay_way_id,
            payment_id=order.payment_id or "",
            checkout_session=provider.recorded_checkout_session(
                order.metadata or {}
            ),
        )

    def lock_unchanged(
        self, order: Order, provider: PaymentProvider | type[PaymentProvider]
    ) -> Order | None:
        """The order's row, locked, if nothing of this changed since it
        was read; ``None`` when another payment was recorded, or the order
        was paid, canceled or given another pay way, meanwhile. Call inside
        ``transaction.atomic``.
        """

        locked = OrderModel.objects.select_for_update().get(pk=order.pk)
        return locked if OpenPayment.of(locked, provider) == self else None


class MintsIntent(Protocol):
    """The signature of ``process_payment``."""

    def __call__(
        self,
        amount: Money,
        order_id: str,
        *,
        order_uuid: str,
        customer_email: str,
        purpose: PaymentPurpose,
        subject: str,
    ) -> tuple[bool, dict[str, Any]]: ...


class PaymentProvider(ABC):
    """A payment service provider, and what it can physically do.

    The capabilities below exist because the payment paths used to ask
    "is the provider code the string ``stripe``". That is a proxy: it
    was right while there were two PSPs and silently becomes wrong the
    moment a third is added, or the moment an existing one gains a flow
    it does not have today. Nothing failed when the proxy was wrong —
    the other branch was simply taken.

    Declarations, not preferences. Whether a merchant *wants* to offer a
    flow is a PayWay/tenant decision; whether the PSP can perform it at
    all is this.

    They are ``ClassVar`` on purpose: every gate that consults them runs
    for tenants that may hold no credentials, and constructing a
    provider raises ``ImproperlyConfigured`` in exactly that case. Read
    them through :func:`get_payment_provider_class`, which never
    instantiates.
    """

    #: Registry key. Matches ``PayWay.provider_code``.
    code: ClassVar[str] = ""

    #: The PSP's name as staff know it — the admin's payment-method
    #: column. The pay way's own name cannot stand in: Viva's seeded
    #: pay way is keyed ``CREDIT_CARD``.
    display_name: ClassVar[StrOrPromise]

    #: The shortest hosted session this PSP will open. A link that must
    #: end sooner than this cannot be created, so the caller refuses.
    min_hosted_session: ClassVar[timedelta] = timedelta(0)

    #: The PSP mints a client-confirmed intent the shopper confirms in the
    #: browser (``process_payment``): how a gift-card purchase is paid. An
    #: order's open intent of this kind (one an older order still holds) is
    #: closed before a hosted link opens. Only providers declaring this
    #: implement ``process_payment``.
    supports_payment_intent: ClassVar[bool] = False
    #: Declared, never defined here: a provider that mints no intent has
    #: no such attribute.
    process_payment: MintsIntent

    #: The shopper is redirected to a page the PSP hosts, for an order
    #: that already exists: how every order is paid online.
    supports_hosted_checkout: ClassVar[bool] = False

    #: ``find_refunds`` identifies a refund by the attempt it was made for.
    #: A provider that cannot (Viva sends no reference) can only say which
    #: refunds of that amount exist on the payment, so a refund the ledger
    #: already holds must not be handed to a second attempt.
    refunds_carry_attempt: ClassVar[bool] = False

    #: The time the calls of :meth:`read_payment` and :meth:`end_payment`
    #: share, when the caller bounds them. ``None``: each call has the
    #: provider's own timeout.
    budget: CallBudget | None = None

    @classmethod
    def is_configured_for_tenant(cls) -> bool:
        """True when the ACTIVE tenant holds the credentials this PSP needs.

        A classmethod, and on the provider, for two reasons. It must run
        without constructing — the constructors raise precisely when
        this would answer False — and the answer differs per PSP, which
        is knowledge the PSP owns. It used to be an ``if code ==``
        ladder in ``PayWayService``, a third place listing the vendors.

        Default True: codes that need no credentials (offline
        processors, an empty code) are configured by definition.
        """
        return True

    @classmethod
    def takes_payment_of(cls, order: Order) -> bool:
        """Whether *order* waits for its payment through this provider. Staff
        can change its pay way (``order.lifecycle.pay_way_change``), and a
        late event of the old one's says nothing of the new."""
        return (
            order.pay_way is not None
            and order.awaits_online_payment
            and order.pay_way.provider_code.lower() == cls.code
        )

    def checkout_session_params(self, order) -> dict[str, Any]:
        """Extra ``create_checkout_session`` kwargs this PSP wants.

        Default empty. Overriding beats a ``if provider_code ==`` in the
        view, which is where this lived and which every new PSP would
        have had to find.
        """
        return {}

    def record_checkout_session(
        self, metadata: dict[str, Any], session_id: str
    ) -> None:
        """Persist a freshly created session reference onto the order.

        Mutates ``metadata`` in place. PSPs differ in shape — one issued
        code replaces the last, another accumulates because the shopper
        may pay on any of them — so the shape belongs to the PSP rather
        than to a branch in the checkout-session view.
        """
        return

    @classmethod
    def recorded_checkout_session(cls, metadata: dict[str, Any]) -> str | None:
        """The session reference ``record_checkout_session`` stored last,
        or ``None``: what a concurrent request compares to learn whether
        another one opened a session meanwhile."""
        return None

    def live_checkout_session(self, order: Order) -> LiveCheckoutSession | None:
        """The order's hosted session that can still be paid, if any.

        Asking for a payment link is idempotent: while one is payable it
        is the answer, so an order never has two links a buyer could pay
        (#643). ``None`` when every session the order had has expired,
        been canceled, or it had none. Raises ``PaymentInProgressError``
        when a session was paid and the order does not know it yet, and
        ``PaymentStatusUnavailableError`` when the provider cannot say:
        a link is then never minted blind.
        """
        return None

    def discard_checkout_session(self, session_id: str) -> None:
        """End a session nobody was given: the one a request opened while
        a concurrent request recorded its own first. Default nothing."""
        return

    @classmethod
    def captured(cls, status: PaymentStatus, data: dict[str, Any]) -> bool:
        """Whether :meth:`get_payment_status`'s answer (*status*, *data*) is
        a payment that took the money, whatever happened to it since.
        Default: paid, or refunded afterwards (Stripe keeps a refunded
        PaymentIntent ``succeeded``)."""
        return status in {PaymentStatus.COMPLETED, PaymentStatus.REFUNDED}

    def close_payment(self, order: Order) -> bool:
        """Stop accepting payment on *order*; True once none can land.

        Called before an unpaid order's stock is released, and before a
        retry replaces the payment. A payment link or session ends by
        itself at the expiry it was created with, which the order stores
        as its hold (``payment_hold_expires_at``), so the default is closed
        once that hold has ended and not before: a failed Viva payment
        order, for one, stays payable until then. A provider whose payment
        object has no expiry (a Stripe PaymentIntent) cancels it here
        instead and needs no wait. False means the payment may still land
        (the hold is running, or the provider says it is past the point of
        no return, processing or succeeded): the order must stay open for
        its webhook.
        """

        return payment_hold.hold_ended(order)

    def read_payment(self, order: Order) -> PaymentReading:
        """Where the payment of the unpaid *order* stands now, for a
        changed checkout that would replace the order, or staff who change
        its pay way (``order.checkout.supersede.end_payments``). Changes
        nothing.

        Raises ``PaymentStatusUnavailableError`` when the provider cannot
        say. Never call it, nor :meth:`end_payment`, with a row locked. A
        provider that cannot end a payment early keeps the wait of
        :meth:`close_payment`: nothing of it is ever ``PAYABLE`` here.
        """

        return PaymentReading(
            PaymentStanding.ENDED
            if payment_hold.hold_ended(order)
            else PaymentStanding.IN_PROGRESS
        )

    def end_payment(
        self, order: Order, payable: tuple[str, ...]
    ) -> PaymentReading:
        """End *payable* (:meth:`read_payment`) now, and read the provider
        back: only ``ENDED`` says nobody can pay the order any more.
        :meth:`close_payment` waits for a link's own expiry; this does not.
        Safe to repeat. Raises as :meth:`read_payment` does."""

        return self.read_payment(order)

    @abstractmethod
    def refund_payment(
        self, payment_id: str, amount: Money, *, idempotency_key: str
    ) -> tuple[bool, dict[str, Any]]:
        """Refund ``amount`` of ``payment_id``.

        ``idempotency_key`` names this one refund attempt and is sent to
        the provider, which must hand back the refund it already made when
        asked again with the same key: a refund whose answer was lost is
        retried under its key (``RefundPayout``), never as a new refund.

        True only for a refund the provider accepted. The data then carries
        ``refund_id`` and ``amount``, the decimal string it paid back; a
        refusal carries ``error``. A failure that does not say whether the
        refund was made (a timeout, a connection error, a 5xx) also carries
        ``outcome_unknown``: the caller must not treat it as a refusal. A
        request that never left (no credentials, no connection made)
        carries ``not_sent``: it says nothing about an earlier request
        under the same key.
        """

    @abstractmethod
    def find_refunds(
        self,
        order: Order,
        payment_id: str,
        amount: Money,
        *,
        idempotency_key: str,
    ) -> list[ProviderRefund] | None:
        """The refunds of *amount* the provider holds on *payment_id* that
        may be the one a refund attempt asked for, or ``None`` when the
        provider could not be read (an error, never "no refund").

        A provider whose refunds carry the attempt
        (:attr:`refunds_carry_attempt`) returns only the refund made for
        *idempotency_key*; one that does not returns every refund of that
        amount on the payment.
        """

    @abstractmethod
    def confirm_refund(
        self, order: Order, payment_id: str, amount: Money, reference: str
    ) -> ProviderRefund | None:
        """The refund the provider holds under *reference* when it is a
        refund of exactly *amount* on *payment_id*, else ``None``: a
        reference that does not exist, belongs to another payment or
        amount, or a provider that could not be read. What staff typed is
        never booked without this answer. The refund's ``refund_id`` is the
        id as the provider writes it, the key its own webhook books under.
        """

    @abstractmethod
    def get_payment_status(
        self, payment_id: str
    ) -> tuple[PaymentStatus, dict[str, Any]]:
        """Where *payment_id* stands, as the provider reports it.

        Raises ``PaymentStatusUnavailableError`` when the provider could not
        be asked or its answer could not be read. That is never a payment
        outcome: answering FAILED for it let the sweep cancel an order whose
        payment was fine (#698).
        """

    @abstractmethod
    def read_disputes(self, payment_id: str) -> dict[str, DisputeReading]:
        """The disputes of the payment as the provider shows them now, by the
        id its reports name them by; empty when it shows none.

        Raises ``PaymentStatusUnavailableError`` when it cannot be asked."""

    @abstractmethod
    def create_checkout_session(
        self, amount: Money, order_id: str, **kwargs
    ) -> tuple[bool, dict[str, Any]]:
        pass


_ISO_NUMERIC_TO_ALPHA: dict[str, str] = {
    numeric: currency.code
    for currency in moneyed.CURRENCIES.values()
    if (numeric := getattr(currency, "numeric", None))
}


def alpha_currency(reported: str | None) -> str | None:
    """Normalise Viva's currency code to the alphabetic form we store.

    Viva reports ISO 4217 in its NUMERIC form as a string — ``"978"`` for
    the euro (Retrieve Transaction in Viva's Payment API spec,
    https://developer.viva.com/apis-for-payments/payment-api/).
    Everything on our side is alphabetic, so returning Viva's value raw
    meant the field held two different vocabularies depending on the
    call, and nothing could compare it. The table comes from the money
    library's own ISO data rather than a hand-written map.

    Returns ``None`` when the code is absent or unknown: a currency we
    cannot name is not a currency we should silently assume is the
    shop's own.
    """
    if not reported:
        return None
    code = str(reported).strip()
    if code.isdigit():
        return _ISO_NUMERIC_TO_ALPHA.get(code.zfill(3))
    return code.upper() or None


def money_from_minor_units(minor: int, currency: str) -> Money:
    """A provider's integer in the currency's smallest unit, as ``Money``.

    Stripe reports every amount as an integer in the smallest unit (1099
    for 10.99 EUR, 10 for 10 JPY; docs.stripe.com/api/charges/create). The
    exponent is the currency's own, taken from ``moneyed`` (``sub_unit``:
    100 for EUR, 1 for JPY, 1000 for BHD) rather than assumed to be two
    decimals.
    """
    code = currency.upper()
    return Money(Decimal(minor) / moneyed.get_currency(code).sub_unit, code)


def provider_amount(reported: object) -> Decimal | None:
    """An amount a provider reported, as a finite ``Decimal``; ``None``
    when it is absent or no finite number.

    Viva's JSON numbers reach us as ``float``, and ``requests`` parses the
    ``NaN`` and ``Infinity`` tokens too, which ``Decimal`` accepts: they
    are no amount, and comparing NaN raises ``InvalidOperation``.
    """
    if reported is None or reported == "":
        return None
    try:
        amount = Decimal(str(reported))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None
