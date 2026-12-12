"""The local copy of the ACS stations."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.utils import timezone

from core.cache.invalidation import mark_model_stale
from shipping_acs import client as acs_client
from shipping_acs import config as acs_config
from shipping_acs.models import AcsStation

logger = logging.getLogger(__name__)


def _to_decimal(value: Any) -> Decimal | None:
    """Coerce an ACS lat/lng value to Decimal, or None for blanks."""
    if value in (None, "", 0):
        return None
    try:
        return Decimal(str(value))
    except TypeError, ValueError, ArithmeticError:
        return None


class AcsStations:
    """The local copy of ACS's stations."""

    @classmethod
    def sync_stations(
        cls,
        *,
        country: str,
        kinds: tuple[int, ...] | None = None,
    ) -> dict[str, int]:
        """Refresh ``AcsStation`` from the ``Acs_Stations`` endpoint.

        Mirrors :meth:`shipping_boxnow.services.lockers.BoxNowLockers.sync_lockers`,
        including the safety guard: when the API returns zero rows for
        a kind we *do not* deactivate existing rows for that kind —
        a transient API failure must not blank the entire local cache.

        ``country`` is required — the caller (``sync_acs_stations``)
        iterates the countries that have an active ACS ``ShippingRate``,
        so there is no longer a single "the" ACS country to default to.
        ``kinds`` defaults to that country's locker kinds plus the
        physical SHOP kind (1) so we keep our generic-shop fallback
        rows up to date. Pass it explicitly to sync a specific kind set.
        """

        country = country.upper()
        if kinds is None:
            country_kinds = acs_config.shop_kinds_for_country(country)
            # Always include kind 1 (physical SHOP) so the fallback
            # tier stays fresh — admins can hide it from the picker
            # via ``shop_kinds_by_country`` without losing the data.
            kinds = tuple(sorted({1, *country_kinds}))

        # A large answer no shopper waits for: its own read timeout.
        client = acs_client.AcsClient(
            timeout=settings.ACS_STATIONS_HTTP_TIMEOUT
        )
        seen_pks: set[int] = set()
        # Track which kinds returned data so deactivation only fires
        # against those kinds. Otherwise a kind whose API call returned
        # zero rows (transient failure) would have all its stations
        # deactivated because they're absent from ``seen_pks`` —
        # exactly the cache-wiping outcome the per-kind ``continue``
        # was meant to prevent.
        successful_kinds: set[int] = set()
        upserted = 0

        for kind in kinds:
            rows = client.stations(country=country, shop_kind=kind)
            if not rows:
                # Zero rows is only suspicious when it CONTRADICTS the
                # cache: active rows exist locally but the API says the
                # kind is empty (transient upstream failure — skip
                # deactivation so the cache survives). A kind that is
                # empty both upstream and locally is a documented,
                # steady state (e.g. GR kind=7 "Smartpoint without
                # locker" has 0 stations since at least 2026-07; CY
                # kind=7 is documented to return nothing) — INFO, not
                # a daily WARNING.
                cached_active = AcsStation.objects.filter(
                    country_code=country,
                    shop_kind=kind,
                    is_active=True,
                ).count()
                if cached_active:
                    logger.warning(
                        "Acs_Stations returned zero rows for country=%s "
                        "kind=%s but %s active cached station(s) exist "
                        "— treating as a transient API failure and "
                        "skipping deactivation to avoid wiping the "
                        "cache.",
                        country,
                        kind,
                        cached_active,
                    )
                else:
                    logger.info(
                        "Acs_Stations: country=%s kind=%s is empty "
                        "upstream and has no cached rows — nothing to "
                        "sync for this kind.",
                        country,
                        kind,
                    )
                continue

            successful_kinds.add(kind)
            for row in rows:
                external_id = (
                    row.get("ACS_SHOP_STATION_ID_EN")
                    or row.get("ACS_SHOP_STATION_ID")
                    or ""
                )
                if not external_id:
                    continue
                # The (external_id, branch_code) PAIR is the locker
                # identity: external_id is the AREA station code shared
                # by every locker in that area (live API 2026-07-25:
                # 1,485 GR lockers, 135 distinct station codes, 1,484
                # distinct pairs). Upserting on external_id alone
                # collapsed each area to a single arbitrary locker and
                # hid ~90% of Smartpoints from the checkout picker.
                station, _created = AcsStation.objects.update_or_create(
                    external_id=external_id,
                    branch_code=str(row.get("ACS_SHOP_BRANCH_ID", "")),
                    defaults={
                        "shop_kind": kind,
                        "name": (row.get("ACS_SHOP_STATION_DESCR") or "")[:255],
                        "address_line_1": (row.get("ACS_SHOP_ADDRESS") or "")[
                            :255
                        ],
                        "city": (row.get("ACS_SHOP_AREA_DESCR") or "")[:120],
                        "postal_code": (row.get("ACS_SHOP_ZIPCODE") or "")[:20],
                        "country_code": country,
                        "phone": (row.get("ACS_SHOP_PHONES") or "")[:120],
                        "working_hours": (
                            row.get("ACS_SHOP_WORKING_HOURS") or ""
                        ),
                        "lat": _to_decimal(row.get("ACS_SHOP_LAT")),
                        "lng": _to_decimal(row.get("ACS_SHOP_LONG")),
                        "is_active": True,
                        "last_synced_at": timezone.now(),
                    },
                )
                seen_pks.add(station.pk)
                upserted += 1
            logger.info(
                "Acs_Stations: country=%s kind=%s synced %s row(s).",
                country,
                kind,
                len(rows),
            )

        # Per-kind deactivation: only deactivate stations of kinds
        # that returned data. A kind that errored out keeps all its
        # rows active so a later successful sync can re-confirm them.
        deactivated = 0
        if seen_pks and successful_kinds:
            deactivated = (
                AcsStation.objects.filter(
                    country_code=country,
                    shop_kind__in=successful_kinds,
                )
                .exclude(pk__in=seen_pks)
                .update(is_active=False)
            )
            if deactivated:
                # ``update`` sends no ``post_save``: the cached station
                # list would keep serving the withdrawn stations, and the
                # shippable countries a locker-only country lost.
                mark_model_stale(AcsStation)

        return {"upserted": upserted, "deactivated": deactivated}
