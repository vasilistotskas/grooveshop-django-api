"""Who is minting a BoxNow parcel, and for how long a claim holds."""

from __future__ import annotations

from typing import Any, NamedTuple

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from shipping_boxnow.models import (
    BoxNowShipment,
)


class Release(NamedTuple):
    """What :meth:`BoxNowMintClaims.release_delivery_lock` released."""

    #: The staff check was cleared.
    staff_check: bool
    #: Unresolved parcels marked resolved.
    parcels: int
    #: Parcels created after a cancel whose cancel is still running, left
    #: alone.
    in_flight: int


class BoxNowMintClaims:
    """Who is minting a BoxNow parcel, and for how long a claim holds."""

    # How long another Celery worker waits before re-attempting a mint
    # that another instance has already started. Larger than the BoxNow
    # HTTP timeout + retry budget so a healthy mint always wins; shorter
    # than the Celery soft-timeout so a crashed worker never permanently
    # strands a shipment. Mirrors AcsMintClaims — see the rationale there
    # for the 300s sizing (stage order 682, 2026-04-29).
    _MINT_CLAIM_TTL_SECONDS = 300

    #: Stamped on a shipment whose parcel BoxNow may hold and nothing local
    #: records: staff check with BoxNow and then release it
    #: (:meth:`release_delivery_lock`). While it is set the order's delivery
    #: is locked as it is under a parcel (``BoxNowCarrier.has_live_voucher``).
    STAFF_CHECK_KEY = "staff_check_at"

    #: Stamped by staff on an entry of ``minted_after_cancel`` or
    #: ``orphan_delivery_requests`` when they release the lock
    #: (:meth:`release_delivery_lock`): they have dealt with that parcel at
    #: BoxNow.
    RESOLVED_KEY = "staff_resolved_at"

    @classmethod
    def holds_an_unresolved_parcel(cls, metadata: dict[str, Any]) -> bool:
        """Whether BoxNow may hold a parcel this shipment's metadata names and
        nothing has dealt with: one created after the shipment was canceled
        whose cancel at BoxNow did not return success (still running, failed,
        or its worker stopped), or one recorded as an orphan (a second parcel
        a race minted). Staff settle it at BoxNow and then release the lock."""
        for entry in metadata.get("minted_after_cancel", []):
            if "canceled_at_boxnow" not in entry and not entry.get(
                cls.RESOLVED_KEY
            ):
                return True
        return any(
            not entry.get(cls.RESOLVED_KEY)
            for entry in metadata.get("orphan_delivery_requests", [])
        )

    @classmethod
    def _hand_to_staff(cls, shipment_pk: int) -> None:
        """Clear the uncertainty stamp and the claim and hand the creation
        to staff: nothing says whether BoxNow holds a parcel, so the
        shipment keeps the delivery lock (:data:`STAFF_CHECK_KEY`) until they
        have checked."""
        with transaction.atomic():
            shipment = BoxNowShipment.objects.select_for_update().get(
                pk=shipment_pk
            )
            shipment.metadata = {
                **(shipment.metadata or {}),
                "mint_started_at": None,
                "creation_uncertain_at": None,
                cls.STAFF_CHECK_KEY: timezone.now().isoformat(),
            }
            shipment.save(update_fields=["metadata", "updated_at"])

    @classmethod
    def cancel_in_flight(cls, entry: dict[str, Any]) -> float | None:
        """The age of a ``minted_after_cancel`` entry whose cancel at BoxNow
        may still be running, else ``None``: it has no outcome yet
        (``canceled_at_boxnow``, ``cancel_error``) and staff have not resolved
        it, and it was recorded less than the claim TTL ago. That bound is
        far beyond one cancel call with its retries, so an older entry with no
        outcome is from a worker that stopped: nothing is running."""
        if (
            "canceled_at_boxnow" in entry
            or "cancel_error" in entry
            or entry.get(cls.RESOLVED_KEY)
        ):
            return None
        age = cls._seconds_since(entry.get("minted_at"))
        if age is not None and age < cls._MINT_CLAIM_TTL_SECONDS:
            return age
        return None

    @classmethod
    def clear_staff_check(cls, shipment_pk: int) -> bool:
        """Clear the staff check (:data:`STAFF_CHECK_KEY`) alone, as pressing
        "Create BoxNow parcel now" does: the alerts that hand a creation to
        staff say to press it only when BoxNow holds no parcel for the order.
        Parcels the metadata names (:meth:`holds_an_unresolved_parcel`) are
        left: only :meth:`release_delivery_lock` resolves those. Returns
        whether there was a check."""
        with transaction.atomic():
            shipment = BoxNowShipment.objects.select_for_update().get(
                pk=shipment_pk
            )
            metadata = shipment.metadata or {}
            if not metadata.get(cls.STAFF_CHECK_KEY):
                return False
            shipment.metadata = {**metadata, cls.STAFF_CHECK_KEY: None}
            shipment.save(update_fields=["metadata", "updated_at"])
            return True

    @classmethod
    def release_delivery_lock(cls, shipment_pk: int) -> Release:
        """What staff do once they have checked BoxNow: clear the staff check
        (:data:`STAFF_CHECK_KEY`) and mark every parcel the metadata names
        unresolved (:meth:`holds_an_unresolved_parcel`) :data:`RESOLVED_KEY`,
        except a ``minted_after_cancel`` one whose cancel is still running
        (:meth:`cancel_in_flight`): it is left, and counted, so that a reissue
        still waits for it. A failed remote cancel records one parcel in both
        lists, so parcels are counted by their ``parcel_id``, once each. Says
        what it released; whether the order's delivery is unlocked is the
        order-wide ``ShippingService.has_live_voucher``, which the caller
        asks."""
        with transaction.atomic():
            shipment = BoxNowShipment.objects.select_for_update().get(
                pk=shipment_pk
            )
            metadata = dict(shipment.metadata or {})
            now = timezone.now().isoformat()
            staff_check = bool(metadata.get(cls.STAFF_CHECK_KEY))
            resolved: set[str | None] = set()
            in_flight = 0
            for key in ("minted_after_cancel", "orphan_delivery_requests"):
                entries = []
                for entry in metadata.get(key, []):
                    if entry.get(cls.RESOLVED_KEY) or (
                        "canceled_at_boxnow" in entry
                    ):
                        entries.append(entry)
                    elif (
                        key == "minted_after_cancel"
                        and cls.cancel_in_flight(entry) is not None
                    ):
                        in_flight += 1
                        entries.append(entry)
                    else:
                        resolved.add(entry.get("parcel_id"))
                        entries.append({**entry, cls.RESOLVED_KEY: now})
                if key in metadata:
                    metadata[key] = entries
            released = Release(
                staff_check=staff_check,
                parcels=len(resolved),
                in_flight=in_flight,
            )
            if released.staff_check or released.parcels:
                metadata[cls.STAFF_CHECK_KEY] = None
                shipment.metadata = metadata
                shipment.save(update_fields=["metadata", "updated_at"])
            return released

    @classmethod
    def _release_mint_claim(
        cls,
        shipment_pk: int,
        *,
        last_error: dict | None = None,
        outcome_uncertain: bool = False,
    ) -> None:
        """Drop the mint claim after a Phase-2 failure.

        Best-effort — uses an inner ``select_for_update`` so a healthy
        worker that grabbed the lock between Phase 1 and Phase 3 isn't
        clobbered. ``last_error`` is stashed for ops diagnostics when
        the failure is a non-retryable BoxNow API error.

        ``outcome_uncertain`` stamps ``metadata['creation_uncertain_at']``:
        the request may have created a parcel BoxNow does not list yet
        (#690). Nothing here clears a stamp. A refusal proves only that
        its own request created nothing, never that an earlier request
        whose answer was lost did not (nothing documents that BoxNow
        checks P410 before an auth or a validation answer, and the token
        call answers any non-200, a 5xx included, with
        ``BoxNowAuthError``). Only a parcel saved or found ends it, or the
        settle time: while the stamp is younger than
        ``BOXNOW_CREATION_SETTLE_SECONDS`` a cancel does not trust an empty
        lookup (:meth:`_cancel_unrecorded_parcel`).
        """
        with transaction.atomic():
            shipment = (
                BoxNowShipment.objects.select_for_update()
                .filter(pk=shipment_pk)
                .first()
            )
            if shipment is None:
                return
            update: dict[str, Any] = {"mint_started_at": None}
            if last_error is not None:
                update["last_error"] = last_error
            if outcome_uncertain:
                update["creation_uncertain_at"] = timezone.now().isoformat()
            shipment.metadata = {**shipment.metadata, **update}
            shipment.save(update_fields=["metadata", "updated_at"])

    @staticmethod
    def _seconds_since(stamp: Any) -> float | None:
        """Seconds since an ISO timestamp, None when unset or unreadable."""
        if not stamp:
            return None
        started = parse_datetime(str(stamp))
        if started is None:
            return None
        if started.tzinfo is None:
            started = timezone.make_aware(started)
        return (timezone.now() - started).total_seconds()

    @classmethod
    def _claim_age(cls, metadata: dict) -> float | None:
        """Seconds since ``metadata['mint_started_at']``, None when unset."""
        return cls._seconds_since(metadata.get("mint_started_at"))

    @classmethod
    def _claim_expired(cls, metadata: dict) -> bool:
        """Whether ``metadata['mint_started_at']`` is a claim older than the
        TTL: no worker holds it any more."""
        age = cls._claim_age(metadata)
        return age is not None and age >= cls._MINT_CLAIM_TTL_SECONDS

    @classmethod
    def _creation_in_flight(cls, metadata: dict) -> float | None:
        """The age of a claim younger than the TTL, else None."""
        age = cls._claim_age(metadata)
        if age is not None and age < cls._MINT_CLAIM_TTL_SECONDS:
            return age
        return None

    @classmethod
    def _creation_unsettled(cls, metadata: dict) -> float | None:
        """The age of a creation of uncertain outcome
        (``metadata['creation_uncertain_at']``) still younger than
        ``BOXNOW_CREATION_SETTLE_SECONDS``, else None. Past it, a lookup by
        ``orderNumber`` is taken as BoxNow's answer (#690)."""
        age = cls._seconds_since(metadata.get("creation_uncertain_at"))
        if age is not None and age < settings.BOXNOW_CREATION_SETTLE_SECONDS:
            return age
        return None
