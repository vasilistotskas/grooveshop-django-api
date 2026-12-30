"""What BOX NOW's reports say of how a parcel ended (``ParcelOutcome``).

By its own words: the Webhook-Based Parcel Tracking Guide v1.4.6 ("Webhook
Event types", and its table of what the customer reads), the API Manual v7.2
(§6.5.3) and the terms of its shipping services (boxnow.gr,
``terms-of-use-for-shipping-services``). Each event, with the quote:
``docs/order/replaced-parcel.md``.
"""

from __future__ import annotations

from collections.abc import Collection

from django.db.models import Exists, OuterRef, Q

from shipping.enum import MAY_STILL_ARRIVE, ParcelOutcome
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.models import BoxNowParcelEvent, BoxNowShipment

#: What each state says by itself. Any other is a scan on the way, and what
#: came before it decides which way (:func:`_scanned_q`). BOX NOW cancels a
#: parcel only while it is ``new``, so a canceled one never left the store.
PARCEL_OUTCOME: dict[str, ParcelOutcome] = {
    BoxNowParcelState.DELIVERED: ParcelOutcome.DELIVERED,
    BoxNowParcelState.RETURNED: ParcelOutcome.RETURNED,
    BoxNowParcelState.EXPIRED: ParcelOutcome.UNCOLLECTED,
    BoxNowParcelState.ACCEPTED_FOR_RETURN: ParcelOutcome.COMING_BACK,
    BoxNowParcelState.MISSING: ParcelOutcome.LOOKED_FOR,
    BoxNowParcelState.LOST: ParcelOutcome.LOOKED_FOR,
    BoxNowParcelState.CANCELED: ParcelOutcome.NEVER_LEFT,
}

#: The states of a parcel that is late and may still be delivered.
MAY_STILL_ARRIVE_STATES: tuple[str, ...] = tuple(
    state
    for state, outcome in PARCEL_OUTCOME.items()
    if outcome in MAY_STILL_ARRIVE
)


def _scanned_q(outcome: ParcelOutcome) -> Q | None:
    """The shipments whose latest report is a scan on the way and whose
    earlier ones say *outcome*, as a ``Q`` on ``BoxNowShipment``; ``None`` for
    an outcome no scan has.

    A parcel out of time leaves the locker for BOX NOW's depot only to go
    back, so a depot scan after ``expired`` turns it around, and from then on
    every scan is on its way to the store. One that was missing or lost and is
    scanned was found, and goes on.
    """
    events = BoxNowParcelEvent.objects.filter(shipment=OuterRef("pk"))
    expired = Q(Exists(events.filter(event_type=BoxNowParcelState.EXPIRED)))
    expired_before = BoxNowParcelEvent.objects.filter(
        shipment=OuterRef("shipment"),
        event_type=BoxNowParcelState.EXPIRED,
        event_time__lt=OuterRef("event_time"),
    )
    turned_around = Q(
        Exists(events.filter(event_type=BoxNowParcelState.ACCEPTED_FOR_RETURN))
    ) | Q(
        Exists(
            events.filter(
                Exists(expired_before), event_type=BoxNowParcelState.IN_DEPOT
            )
        )
    )
    match outcome:
        case ParcelOutcome.COMING_BACK:
            return turned_around
        case ParcelOutcome.UNCOLLECTED:
            return expired & ~turned_around
    return None


def outcome_of(shipment: BoxNowShipment, state: str) -> ParcelOutcome | None:
    """What *state*, reported and recorded for *shipment*, says of how its
    parcel ended, or ``None`` while it is on its way to the customer."""
    if state in PARCEL_OUTCOME:
        return PARCEL_OUTCOME[state]
    row = BoxNowShipment.objects.filter(pk=shipment.pk)
    return next(
        (
            outcome
            for outcome in ParcelOutcome
            if (scanned := _scanned_q(outcome)) is not None
            and row.filter(scanned).exists()
        ),
        None,
    )


def outcome_q(outcomes: Collection[ParcelOutcome]) -> Q:
    """:func:`outcome_of` the state each shipment is in, as a ``Q`` on
    ``BoxNowShipment``: those with one of *outcomes*."""
    rule = Q(
        parcel_state__in=[
            state
            for state, outcome in PARCEL_OUTCOME.items()
            if outcome in outcomes
        ]
    )
    for outcome in outcomes:
        if (scanned := _scanned_q(outcome)) is not None:
            rule |= ~Q(parcel_state__in=PARCEL_OUTCOME) & scanned
    return rule
