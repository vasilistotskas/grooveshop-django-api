"""ACS live price quotes (``ACS_Price_Calculation``), cached by weight bracket."""

from __future__ import annotations

import logging

from django.core import cache as django_cache
from django.utils import timezone

from shipping.exceptions import ShippingLivePriceUnresolvedError
from shipping_acs import client as acs_client
from shipping_acs import config as acs_config
from shipping_acs.exceptions import AcsAPIError, AcsConfigError
from shipping_acs.services.common import kg_from_grams

logger = logging.getLogger(__name__)

# How long a live price is trusted, and how long "ACS gave none"
# is: a failed call is remembered briefly, so neither a polled
# quote nor every order during an ACS outage asks again, and order
# creation (which reads the cache alone) can tell "ACS gave no price,
# charge the stored rate" from "nobody asked yet".
_QUOTE_TTL_SECONDS = 300
_NO_QUOTE_TTL_SECONDS = 60
_NO_QUOTE = "none"
# The version is in the key because two releases read one Redis
# while a deploy rolls. v2 is the first to store ``_NO_QUOTE``; the
# release before it calls ``float()`` on whatever it finds under
# the unversioned key, so the marker there would fail every
# ACS-priced request it served until the entry expired. A release
# that changes what an entry holds takes the next version.
_QUOTE_KEY_PREFIX = "acs:price_quote:v2"

# ACS minimum chargeable weight per published tariff. Anything
# below 500g is billed at 500g.
_MIN_CHARGEABLE_GRAMS = 500


def _bucket_weight_grams(weight_grams: int | None) -> int:
    """Bucket cart weight to the ACS billing brackets so the cache
    key collapses ``487g`` and ``499g`` to the same quote without
    bombarding the ACS API. The brackets mirror the published
    tariff steps: 0.5, 1, 2, 3, 4, 5, 6 kg, then 1 kg increments.
    """
    if weight_grams is None or weight_grams <= 0:
        return _MIN_CHARGEABLE_GRAMS
    if weight_grams <= 500:
        return 500
    if weight_grams <= 1000:
        return 1000
    if weight_grams <= 2000:
        return 2000
    # 1 kg buckets up to 6 kg.
    if weight_grams <= 6000:
        return ((weight_grams + 999) // 1000) * 1000
    # > 6 kg: round up to next kg.
    return ((weight_grams + 999) // 1000) * 1000


def _fetch_live_quote(
    *,
    country_id: str | None,
    region_id: str | None,
    currency: str,
    weight_grams: int | None = None,
    cached_only: bool = False,
) -> tuple[float, str] | None:
    """Call ACS_Price_Calculation with caching + graceful failure.

    The answer is cached either way: a price for
    ``_QUOTE_TTL_SECONDS``, a failure (``None``: the stored rate is
    charged) for ``_NO_QUOTE_TTL_SECONDS``. ``cached_only`` reads
    that cache and never calls ACS; with no entry it raises
    ``ShippingLivePriceUnresolvedError``.

    Uses ``weight_grams`` bucketed to the ACS billing brackets so
    the customer-shown quote matches what the voucher API will
    actually charge. Falls back to the 500g floor when the cart
    weight isn't known (e.g. quote-only call without items).

    Cache key: (country, region, weight bucket). 5-minute TTL so
    an admin tariff change propagates without a cache flush.
    """
    # ACS_Price_Calculation requires both Origin and Destination
    # station codes. Empty/missing values return
    # ``Άγνωστο κατάστημα παραλαβής``. The merchant pickup branch
    # is parsed from the billing code (or via metadata override —
    # see ``src/shipping_acs/config.py::station_origin``). When we
    # don't have a destination yet (sidebar quote pre-address)
    # we use origin for both — ACS prices intra-region same as
    # the merchant's home region (~+0.20€ delta to inter-region),
    # well under the flat-rate baseline.
    origin = acs_config.station_origin()
    if not origin:
        logger.warning(
            "ACS_STATION_ORIGIN not configured — falling back to "
            "flat rate. Set ShippingProvider(code='acs').metadata"
            "['station_origin'] in admin or check the format of "
            "ACS_BILLING_CODE."
        )
        return None
    destination = origin

    bucketed_grams = _bucket_weight_grams(weight_grams)
    cache_key = (
        f"{_QUOTE_KEY_PREFIX}:{country_id or '-'}:{region_id or '-'}"
        f":{bucketed_grams}:{origin}:{destination}"
    )
    cached = django_cache.cache.get(cache_key)
    if cached == _NO_QUOTE:
        return None
    if cached is not None:
        return (float(cached), currency)
    if cached_only:
        raise ShippingLivePriceUnresolvedError

    amount = _ask_live_quote(origin, destination, bucketed_grams)
    if amount is None:
        django_cache.cache.set(
            cache_key, _NO_QUOTE, timeout=_NO_QUOTE_TTL_SECONDS
        )
        return None
    django_cache.cache.set(cache_key, amount, timeout=_QUOTE_TTL_SECONDS)
    return (amount, currency)


def _ask_live_quote(
    origin: str, destination: str, bucketed_grams: int
) -> float | None:
    """One ``ACS_Price_Calculation`` call; ``None`` for any failure
    (logged), which the caller answers with the stored rate."""
    try:
        client = acs_client.AcsClient()
        response = client.price_calculation(
            {
                "Billing_Category": 2,
                "Acs_Station_Origin": origin,
                "Acs_Station_Destination": destination,
                # ACS reads numeric strings with the Greek locale
                # (comma-decimal). ``kg_from_grams`` returns the
                # already-formatted ``"0,5"`` / ``"2,5"`` string —
                # use the same helper that the voucher mint uses
                # so the quote and the charge match exactly.
                "Weight": kg_from_grams(bucketed_grams),
                "Charge_Type": 2,
                "Pickup_Date": timezone.localdate().isoformat(),
            }
        )
    except (AcsConfigError, AcsAPIError) as exc:
        logger.warning(
            "ACS_Price_Calculation failed (%s) — falling back to flat rate.",
            exc,
        )
        return None
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning(
            "Unexpected error during ACS price quote: %s — "
            "falling back to flat rate.",
            exc,
        )
        return None

    # ACS returns a 200 with ``Error_Message`` populated for
    # business errors (e.g. unknown station). Surface those in
    # logs so an operator can correct the metadata, then fall
    # back to the flat rate.
    error_message = response.get("Error_Message") if response else None
    if error_message:
        # Don't log the station codes themselves — they derive from
        # ACS_BILLING_CODE (CodeQL py/clear-text-logging-sensitive-
        # data); the operator can read them from the provider
        # metadata / billing code directly.
        logger.warning(
            "ACS_Price_Calculation business error: %s — falling "
            "back to flat rate. Check ShippingProvider metadata "
            "['station_origin'] / ACS_BILLING_CODE.",
            error_message,
        )
        return None

    amount_raw = response.get("Total_Ammount") or response.get("Basic_Ammount")
    if amount_raw is None:
        return None
    # ACS responses follow the same Greek locale as their request
    # body: comma-decimal. ``float("47,01")`` raises ValueError so
    # without the swap every live quote silently falls back to the
    # flat rate.
    normalised = (
        amount_raw.replace(",", ".")
        if isinstance(amount_raw, str)
        else amount_raw
    )
    try:
        amount = float(normalised)
    except TypeError, ValueError:
        logger.warning(
            "Could not parse ACS price quote amount %r — "
            "falling back to flat rate.",
            amount_raw,
        )
        return None
    return amount
