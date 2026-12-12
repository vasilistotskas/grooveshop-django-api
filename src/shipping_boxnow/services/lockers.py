"""Syncing BoxNow's locker catalogue."""

from __future__ import annotations

import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from core.cache.invalidation import mark_model_stale
from core.db.locks import LockWaitRanOut
from shipping_boxnow import catalogue as boxnow_catalogue
from shipping_boxnow import client as boxnow_client
from shipping_boxnow.enum import (
    BoxNowLockerType,
)
from shipping_boxnow.locks import writing_lockers
from shipping_boxnow.models import (
    BoxNowLocker,
)

logger = logging.getLogger(__name__)


def _coordinate(raw: Any) -> Decimal | None:
    """A latitude/longitude we can actually store, or None.

    Bounds are geographic, not column capacity: a latitude of 500 is
    nonsense whatever the column allows, and checking the real range
    also keeps the value inside ``Decimal(max_digits=10,
    decimal_places=7)``.
    """
    try:
        value = Decimal(str(raw))
    except InvalidOperation, TypeError, ValueError:
        return None
    if not value.is_finite():
        return None
    return value


def _has_usable_coordinates(dest: dict) -> bool:
    lat = _coordinate(dest.get("lat"))
    lng = _coordinate(dest.get("lng"))
    if lat is None or lng is None:
        return False
    return abs(lat) <= 90 and abs(lng) <= 180


class BoxNowLockers:
    """Syncing BoxNow's locker catalogue."""

    @classmethod
    def sync_lockers(cls) -> dict[str, int]:
        """
        Fetch all BoxNow APM lockers from the API and upsert them into
        the local ``BoxNowLocker`` table.

        Designed to be called by the ``sync_boxnow_lockers`` Celery beat
        task on a daily schedule.  Returns a summary dict so the task
        can log the outcome.

        Strategy
        --------
        We collect all ``external_id`` values returned by BoxNow and
        process them in batches of 100 inside their own ``atomic``
        blocks.  After all batches are done, any locker whose
        ``external_id`` is absent from the API response for
        ``BOXNOW_LOCKER_ABSENT_SYNCS_BEFORE_DEACTIVATION`` syncs in a row
        is marked ``is_active=False``; a list that is empty or smaller
        than ``BOXNOW_LOCKER_SYNC_MIN_FRACTION`` of the active lockers
        changes no counter and deactivates nothing.

        Returns:
            ``{"created": N, "updated": M, "deactivated": K,
            "skipped_no_country": S}``
        """
        started = time.monotonic()
        client = boxnow_client.BoxNowClient()
        # The partner id IS the account identity: a catalogue fetched
        # under one partner is meaningless to another. Staging spent an
        # afternoon failing every voucher with "invalid locker" because
        # its table held production's lockers while its credentials
        # pointed at a different partner, and nothing in the logs said
        # so. Always state whose catalogue this is.
        logger.info(
            "sync_lockers: fetching APM destinations for partner=%s",
            client.partner_id,
            extra={"boxnow_partner_id": client.partner_id},
        )
        destinations: list[dict] = client.list_destinations(location_type="apm")
        known_before = BoxNowLocker.objects.count()
        logger.info(
            "sync_lockers: BoxNow returned %d destinations for partner=%s "
            "in %.2fs (we currently hold %d) — sample ids: %s",
            len(destinations),
            client.partner_id,
            time.monotonic() - started,
            known_before,
            # Enough to eyeball against a failing shipment's locker id.
            [str(d.get("id", "")) for d in destinations[:5]],
            extra={
                "boxnow_partner_id": client.partner_id,
                "boxnow_destinations": len(destinations),
                "boxnow_known_before": known_before,
            },
        )

        # The baseline of the guard below, taken before the upserts: the
        # lockers this response adds must not raise the bar it is held to.
        active_before = BoxNowLocker.objects.filter(is_active=True).count()
        seen_external_ids: set[str] = set()
        created_count = 0
        updated_count = 0
        skipped_no_country = 0
        batch_size = 100

        for batch_start in range(0, len(destinations), batch_size):
            batch = destinations[batch_start : batch_start + batch_size]
            with writing_lockers():
                for dest in batch:
                    external_id: str = str(dest.get("id", ""))
                    if not external_id:
                        logger.warning(
                            "sync_lockers: destination with no id — "
                            "skipping: %r",
                            dest,
                        )
                        continue

                    # A destination we cannot place on a map is not a
                    # destination. BoxNow's stage catalogue serves one
                    # locker whose coordinates lost their decimal point
                    # (lat "96065874308606"), and the column is
                    # Decimal(10, 7) — so the INSERT raised
                    # NumericValueOutOfRange, the batch rolled back and
                    # the whole catalogue sync died on one bad row.
                    # Staging therefore kept serving production's locker
                    # ids and every voucher it minted came back P402
                    # "invalid locker".
                    if not _has_usable_coordinates(dest):
                        logger.warning(
                            "sync_lockers: destination %s has coordinates "
                            "outside the world (lat=%r lng=%r) — skipping "
                            "it rather than failing the whole sync",
                            external_id,
                            dest.get("lat"),
                            dest.get("lng"),
                            extra={"boxnow_locker_external_id": external_id},
                        )
                        continue

                    # A rate belongs to a country's zone: a locker we
                    # can't place in a country can't be checked against
                    # the destination's rates, and
                    # defaulting to GR used to let a Cypriot locker with
                    # dropped country data mint as if it were Greek.
                    # Skipped rather than deactivated — added to
                    # ``seen_external_ids`` so an existing row keeps its
                    # last-known-good country until BoxNow sends one
                    # again, instead of being marked inactive because
                    # one sync response glitched.
                    if not (dest.get("country") or "").strip():
                        skipped_no_country += 1
                        seen_external_ids.add(external_id)
                        logger.warning(
                            "sync_lockers: destination %s has no country — "
                            "skipping it rather than defaulting to GR",
                            external_id,
                            extra={"boxnow_locker_external_id": external_id},
                        )
                        continue

                    seen_external_ids.add(external_id)

                    _locker, was_created = (
                        BoxNowLocker.objects.update_or_create(
                            external_id=external_id,
                            defaults=cls._locker_defaults_from_dest(dest),
                        )
                    )
                    if was_created:
                        created_count += 1
                    else:
                        updated_count += 1

        # --- Withdraw lockers the partner stopped returning ----------------
        # The partner list churns about 3% a day, so one absence withdraws
        # nothing: an active locker it did not return counts an absence, and
        # is deactivated at BOXNOW_LOCKER_ABSENT_SYNCS_BEFORE_DEACTIVATION
        # in a row. A returned locker was reset and reactivated above.
        deactivated_count = 0
        too_small = (
            len(seen_external_ids)
            < active_before * settings.BOXNOW_LOCKER_SYNC_MIN_FRACTION
        )
        if not seen_external_ids or too_small:
            # An empty or far smaller list is an error response, not a
            # withdrawal of the rest: nothing moves, the counters included,
            # so a bad answer cannot count towards a deactivation.
            logger.error(
                "sync_lockers: partner=%s returned %d destinations for %d "
                "active lockers (minimum fraction %s) — no locker "
                "deactivated and no absence counted",
                client.partner_id,
                len(seen_external_ids),
                active_before,
                settings.BOXNOW_LOCKER_SYNC_MIN_FRACTION,
                extra={
                    "boxnow_partner_id": client.partner_id,
                    "boxnow_destinations": len(seen_external_ids),
                    "boxnow_active": active_before,
                },
            )
        else:
            with writing_lockers():
                absent = BoxNowLocker.objects.filter(is_active=True).exclude(
                    external_id__in=seen_external_ids
                )
                absent_count = absent.update(
                    consecutive_absent_syncs=F("consecutive_absent_syncs") + 1
                )
                deactivated_count = BoxNowLocker.objects.filter(
                    is_active=True,
                    consecutive_absent_syncs__gte=(
                        settings.BOXNOW_LOCKER_ABSENT_SYNCS_BEFORE_DEACTIVATION
                    ),
                ).update(is_active=False)
            if deactivated_count:
                # ``update`` sends no ``post_save``: the cached locker
                # list would keep serving the withdrawn lockers.
                mark_model_stale(BoxNowLocker)
            # Wholesale absence means this catalogue belongs to a
            # DIFFERENT partner than the rows we already had — the exact
            # shape of a credentials/data mismatch, and the reason every
            # subsequent voucher would fail with "invalid locker".
            if known_before and absent_count > known_before / 2:
                logger.warning(
                    "sync_lockers: partner=%s did not return %d of %d "
                    "existing lockers — the local catalogue likely belongs "
                    "to a different BoxNow account. Vouchers minted "
                    "against the old ids will be rejected as invalid "
                    "lockers.",
                    client.partner_id,
                    absent_count,
                    known_before,
                    extra={
                        "boxnow_partner_id": client.partner_id,
                        "boxnow_absent": absent_count,
                        "boxnow_known_before": known_before,
                    },
                )

        # A locker created or reactivated here has no sizes until the
        # catalogue names it: the store's last catalogue may already, so
        # the order a resync runs for is not refused until the next run.
        try:
            boxnow_catalogue.apply_remembered_catalogues()
        except LockWaitRanOut:
            # The absences above are committed: a task retry would run
            # the sync again and count them twice. The hourly catalogue
            # run sizes the new lockers instead.
            logger.warning(
                "sync_lockers: partner=%s — another locker writer held the "
                "lock past the timeout; the next catalogue run sizes the "
                "new lockers",
                client.partner_id,
                extra={"boxnow_partner_id": client.partner_id},
            )

        logger.info(
            "sync_lockers: partner=%s created=%d updated=%d deactivated=%d "
            "skipped_no_country=%d active=%d in %.2fs",
            client.partner_id,
            created_count,
            updated_count,
            deactivated_count,
            skipped_no_country,
            BoxNowLocker.objects.filter(is_active=True).count(),
            time.monotonic() - started,
            extra={
                "boxnow_partner_id": client.partner_id,
                "boxnow_created": created_count,
                "boxnow_updated": updated_count,
                "boxnow_deactivated": deactivated_count,
                "boxnow_skipped_no_country": skipped_no_country,
            },
        )
        return {
            "created": created_count,
            "updated": updated_count,
            "deactivated": deactivated_count,
            "skipped_no_country": skipped_no_country,
        }

    @staticmethod
    def _locker_defaults_from_dest(dest: dict) -> dict:
        """
        Build the ``defaults`` dict for ``BoxNowLocker.update_or_create``
        from a raw BoxNow destination object.

        BoxNow field names use camelCase; we map them to our snake_case
        columns here so ``sync_lockers`` stays readable.
        """
        raw_type = dest.get("locationType", "apm")
        try:
            locker_type = BoxNowLockerType(raw_type)
        except ValueError:
            locker_type = BoxNowLockerType.APM

        # BoxNow returns the address fields at the **top level** of the
        # destination object (``addressLine1`` / ``postalCode`` /
        # ``country``), not nested under an ``address`` sub-object. The
        # previous version of this method walked a non-existent
        # ``dest["address"]`` dict, so every synced locker landed in
        # the DB with empty address fields — silently breaking
        # postal-code filtering and the admin display.
        return {
            "type": locker_type,
            # "" not NULL — see the model. The serializer is what turns
            # a blank into the null the API contract publishes.
            "image_url": dest.get("imageUrl") or "",
            "lat": dest.get("lat", 0),
            "lng": dest.get("lng", 0),
            "title": dest.get("title", ""),
            "name": dest.get("name", ""),
            "address_line_1": dest.get("addressLine1", ""),
            "address_line_2": dest.get("addressLine2", ""),
            "postal_code": dest.get("postalCode", ""),
            "country_code": (dest.get("country") or "").strip().upper(),
            "note": dest.get("note", ""),
            "is_active": True,
            "consecutive_absent_syncs": 0,
            "last_synced_at": timezone.now(),
        }
