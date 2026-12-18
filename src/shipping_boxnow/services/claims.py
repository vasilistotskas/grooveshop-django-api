"""Who is minting a BoxNow parcel, and for how long a claim holds."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from shipping_boxnow.models import (
    BoxNowShipment,
)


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
    #: (:meth:`clear_staff_check`). While it is set the order's delivery is
    #: locked as it is under a parcel (``BoxNowCarrier.has_live_voucher``).
    STAFF_CHECK_KEY = "staff_check_at"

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
    def clear_staff_check(cls, shipment_pk: int) -> bool:
        """Release the delivery lock staff were handed
        (:data:`STAFF_CHECK_KEY`) once they have checked BoxNow. Returns
        whether there was one."""
        with transaction.atomic():
            shipment = BoxNowShipment.objects.select_for_update().get(
                pk=shipment_pk
            )
            metadata = shipment.metadata or {}
            if metadata.get(cls.STAFF_CHECK_KEY) is None:
                return False
            shipment.metadata = {**metadata, cls.STAFF_CHECK_KEY: None}
            shipment.save(update_fields=["metadata", "updated_at"])
            return True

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
