from __future__ import annotations

from django.utils.translation import gettext_lazy as _
lazy from django_stubs_ext import StrOrPromise


class ShippingError(Exception):
    """Base class for shipping-abstraction errors."""


class ShippingProviderNotFoundError(ShippingError):
    """Raised when a provider code is not registered in the carrier registry."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(
            f"Shipping provider '{code}' is not registered. "
            "Make sure its app is in INSTALLED_APPS and AppConfig.ready() "
            "calls register_provider()."
        )


class ShippingUnavailableError(ShippingError):
    """No active ``ShippingRate`` matches (provider, kind, country).

    Raised by :meth:`shipping.rates.ShippingRates.active_rate` —
    the single gate every quote and every order-creation path goes
    through. Covers every reason a combination can be unavailable: the
    provider is inactive or unconfigured, the kind is disabled, or
    simply no rate row exists for that country (the common Cyprus
    case: a rate must be added before the country becomes orderable
    for that carrier).
    """

    def __init__(
        self,
        *,
        provider_code: str | None,
        kind: str,
        country_code: str | None,
    ) -> None:
        self.provider_code = provider_code
        self.kind = kind
        self.country_code = country_code
        super().__init__(
            f"No active shipping rate for provider={provider_code!r} "
            f"kind={kind!r} country={country_code!r}."
        )


class ShippingRegionUnavailableError(ShippingUnavailableError):
    """The carrier delivers this kind in the country, but not to the region.

    The zone the region resolves to (``shipping.zones.zone_for``) has no
    active rate for (provider, kind), while another zone of the same
    country has one: the store does not deliver this way to that region
    (an island, say), though it does elsewhere in the country.
    """

    def __init__(
        self,
        *,
        provider_code: str | None,
        kind: str,
        country_code: str | None,
        region_code: str,
    ) -> None:
        super().__init__(
            provider_code=provider_code, kind=kind, country_code=country_code
        )
        self.region_code = region_code


class ShippingWeightExceededError(ShippingError):
    """The cart's weight exceeds the resolved rate's ``max_weight_grams``.

    Raised by :meth:`shipping.rates.ShippingRates.assert_available`
    once a rate has been found but the parcel is too heavy for it —
    e.g. a Cyprus BoxNow rate capped at 4 kg.
    """

    def __init__(self, *, weight_grams: int, max_weight_grams: int) -> None:
        self.weight_grams = weight_grams
        self.max_weight_grams = max_weight_grams
        super().__init__(
            f"Cart weight {weight_grams}g exceeds the "
            f"{max_weight_grams}g cap for this shipping option."
        )


class ShippingParcelTooLargeError(ShippingError):
    """The cart's items do not fit the carrier's largest parcel.

    Raised through :meth:`shipping.interfaces.ShippingCarrierInterface.
    assert_parcel_fits` by
    :meth:`shipping.rates.ShippingRates.assert_available`, next to the weight cap: a locker carrier with
    fixed compartments cannot take an order whose items, packed, exceed
    its biggest one.
    """

    def __init__(self, *, detail: str) -> None:
        super().__init__(
            f"The cart does not fit the carrier's parcels: {detail}"
        )


class ShipmentAwaitingPaymentError(ShippingError):
    """A courier shipment was requested for an order that still owes payment.

    Raised by every carrier's mint choke point while
    ``Order.awaits_online_payment`` is True. A voucher minted for such an
    order ships goods nobody has paid for: an online-paid voucher carries
    no cash-on-delivery amount, so the courier hands the parcel over for
    free, and the mint also advances the order to PROCESSING.

    Deliberately not a carrier API error, so no Celery retry policy
    (``AcsRetryableError`` / ``BoxNowRetryableError``) matches it and no
    "shipment creation failed" alert fires: nothing is broken — the
    payment webhook dispatches the mint once the shopper pays.
    """

    def __init__(self, order_id: int) -> None:
        self.order_id = order_id
        super().__init__(
            f"Order {order_id} is still awaiting its online payment — a "
            "courier shipment is only created once the payment is confirmed."
        )


class CarrierError(Exception):
    """A courier integration failed: the courier refused, or gave no answer.

    The base of every carrier app's errors (``AcsError``, ``BoxNowError``),
    so code that reaches the order's courier through ``ShippingService``
    can tell a courier failure from a bug in our own code without
    importing each carrier. Anything else that escapes a carrier call is
    ours to fix, never the courier's answer.
    """


class CarrierAPIError(CarrierError):
    """The courier's API answered with an error (``AcsAPIError``,
    ``BoxNowAPIError``): a refusal of the request, or, as a subclass that
    is also a :class:`CarrierUnavailableError`, an answer to act on later.

    :attr:`text` is the message the error carries, the one a view may
    show: the courier's own words, or, for a :class:`CarrierBusyError`,
    ours. Never ``str(exc)``, which holds the call's details for the log.
    """

    @property
    def text(self) -> str:
        raise NotImplementedError


class CarrierUnavailableError(CarrierError):
    """The courier gave no answer to act on.

    Unreachable, timed out, failed on its side (HTTP 5xx), rejected the
    call at its auth layer, has no credentials configured, or the same
    request is already in flight. Unlike a plain :class:`CarrierError`
    the courier did not judge the request, so nothing is known about the
    parcel and asking again later may succeed.
    """


class CarrierBusyError(CarrierUnavailableError):
    """Our own refusal: the same work is already running.

    A creation or a cancel of this shipment is in flight, or a creation
    of uncertain outcome is still settling, so nothing was asked of the
    courier. Retryable like any :class:`CarrierUnavailableError`, but the
    message says what to wait for, so an API answers it as a 409 with
    that text instead of "the courier cannot be reached".
    """


class ShippingLivePriceUnresolvedError(ShippingError):
    """A carrier's live price was asked for from the cache alone, and the
    cache holds no answer for it.

    Raised by a carrier's ``live_quote(cached_only=True)``: the caller
    holds row locks and must not wait on the carrier
    (``OrderQuoteService.quote(lock=True)``). The price is resolved, and
    cached, before the locks are taken; a miss means what it was resolved
    for is no longer what is being priced.
    """


class PickupPointCheckUnavailableError(Exception):
    """A pickup point the catalogue misses could not be looked for again:
    the cache that holds the resync guard is down
    (``pickup_points.pickup_point_address``). Nothing is known about the
    point, so it is not refused as unknown; the same order may succeed
    once the cache is back."""


class ShipmentNotNeededError(ShippingError):
    """A courier shipment was requested for an order that ships nothing.

    Raised by every carrier's mint choke point when ``Order.ships_nothing``
    holds (canceled, refunded as an order, or its payment all went back)
    or the carrier retired the shipment. A parcel for such an order would
    hand over goods nobody keeps paying for. Like
    :class:`ShipmentAwaitingPaymentError`, not a carrier API error: no
    retry policy matches it and no "creation failed" alert fires.
    """

    def __init__(self, order_id: int) -> None:
        self.order_id = order_id
        super().__init__(
            f"Order {order_id} ships nothing: it was canceled or refunded, "
            "or its shipment was retired, so no courier shipment is created."
        )


class VoucherNotRequestedError(ShippingError):
    """A courier shipment was requested for an order whose parcel goes some
    other way (``shipping.voucher_requests``): shipped by hand with another
    courier, say, while the request waited. Like
    :class:`ShipmentNotNeededError`, no retry policy matches it and no
    "creation failed" alert fires; the order gets a note with *why*
    (``shipping.alerts.note_voucher_not_requested``).

    *asked_before*: an earlier request may have reached the courier, whose
    voucher can still come, so there is nothing to note yet.
    """

    def __init__(
        self, order_id: int, *, why: StrOrPromise, asked_before: bool = False
    ) -> None:
        self.order_id = order_id
        self.why = why
        self.asked_before = asked_before
        super().__init__(
            f"No courier shipment is requested for order {order_id}: {why}"
        )


PICKUP_POINT_TOO_SMALL = _(
    "This locker has no compartment for your order's size. Choose another one."
)


PICKUP_POINT_SIZE_UNKNOWN = _(
    "We cannot confirm yet that this locker takes your order's size. "
    "Choose another one."
)


class PickupPointUnfit(ValueError):
    """The pickup point cannot be confirmed to take the order's parcel: no
    order is sent there (``assert_pickup_point_fits``). ``code`` is the
    stable code the API answers with, ``message`` what the shopper reads."""

    code: str
    message: StrOrPromise


class PickupPointTooSmall(PickupPointUnfit):
    """The pickup point lists the compartment sizes it has, and not the
    order's."""

    code = "pickup_point_too_small"
    message = PICKUP_POINT_TOO_SMALL


class PickupPointSizeUnknown(PickupPointUnfit):
    """The pickup point's compartment sizes are not known yet (a locker the
    carrier's size list does not hold yet): whether it takes the order
    cannot be told."""

    code = "pickup_point_size_unknown"
    message = PICKUP_POINT_SIZE_UNKNOWN
