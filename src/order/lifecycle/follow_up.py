"""The "follow up" flag: an order a person has to look at before it ships.

The store owner's purpose is customer service. A shopper who ordered N
calendar days ago and has no parcel is about to write in; counting from
placement catches both an order nobody shipped and a parcel stuck in
transit, and a reason says which. An open order whose parcel the carrier
canceled ships nothing until staff decide, so it is flagged at once. So is one
whose parcel is late at its carrier and may still arrive: the customer may
need a call.

The rule is one queryset (``OrderQuerySet.needing_follow_up``); the
admin badge, its filter and the dashboard counter all read it, so they
cannot disagree. Nothing is stored: the flag disappears by itself when the
order is delivered, completed, returned, canceled or refunded, or when its
canceled parcel is replaced.

An order needs follow-up when it is not an online order still waiting for
its payment (an unpaid card order is an abandoned checkout, not a parcel to
chase) and EITHER:

* it was placed on a local day at least ``ORDER_FOLLOW_UP_DAYS`` days ago
  (store timezone, whole calendar days: an order placed on day D is
  flagged from 00:00 on day D+N) and its status is PENDING, PROCESSING or
  SHIPPED; ``0`` switches this part off; OR
* its status is PENDING or PROCESSING and its carrier shipment is canceled
  (``ShippingService.canceled_shipment_q``: a BoxNow parcel canceled while
  the order stayed open), whatever its age: staff create a new parcel or
  cancel the order; OR
* its status is PENDING, PROCESSING or SHIPPED and its carrier says that the
  parcel was not collected in time, or that it is looking for it
  (``shipping.enum.MAY_STILL_ARRIVE``): of the parcel the order follows, not
  of one that another took the place of.
"""

from __future__ import annotations

import operator
from collections.abc import Collection
from datetime import datetime, time, timedelta
from functools import reduce

from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrPromise

from core import store_settings
from order.enum.status import OrderStatus
from order.managers.order import awaiting_online_payment_q
from order.models.order import Order
from shipping.enum import MAY_STILL_ARRIVE, ParcelOutcome
from shipping.followed_parcel import followed_parcel_outcome_q
from shipping.interfaces import registered_providers
from shipping.services import ShippingService

FOLLOW_UP_DAYS_SETTING = "ORDER_FOLLOW_UP_DAYS"


def follow_up_days() -> int:
    """The store's threshold in calendar days; ``0`` means off."""

    return max(
        0,
        int(store_settings.store_setting(FOLLOW_UP_DAYS_SETTING)),
    )


def follow_up_statuses() -> list[OrderStatus]:
    """Statuses in which a shopper is still waiting for the parcel."""
    groups = OrderStatus.get_status_groups()
    return [*groups["needs_processing"], *groups["in_transit"]]


def follow_up_cutoff(days: int, now: datetime | None = None) -> datetime | None:
    """Orders placed before this instant are ``days`` or more days old.

    The first instant of the local day ``days - 1`` days before today:
    an order placed on local day D is older than the cutoff exactly from
    day D+days. ``None`` when ``days`` is 0 (off).
    """
    if days <= 0:
        return None
    today = timezone.localdate(now)
    return timezone.make_aware(
        datetime.combine(today - timedelta(days=days - 1), time.min)
    )


def _waited_q(now: datetime | None = None) -> Q | None:
    """The shopper waited ``ORDER_FOLLOW_UP_DAYS``; ``None`` when off."""
    cutoff = follow_up_cutoff(follow_up_days(), now)
    if cutoff is None:
        return None
    return Q(status__in=follow_up_statuses(), created_at__lt=cutoff)


def canceled_shipment_q() -> Q | None:
    """An open order whose carrier shipment is canceled; ``None`` when no
    carrier leaves one."""

    canceled = ShippingService.canceled_shipment_q()
    if canceled is None:
        return None
    needs_processing = OrderStatus.get_status_groups()["needs_processing"]
    return Q(status__in=needs_processing) & canceled


def late_parcel_q(
    outcomes: Collection[ParcelOutcome] = MAY_STILL_ARRIVE,
) -> Q:
    """An open order whose parcel, the one it follows, is late at its carrier
    and may still arrive."""
    return Q(status__in=follow_up_statuses()) & followed_parcel_outcome_q(
        *outcomes
    )


def follow_up_q(now: datetime | None = None) -> Q:
    """The rule as a ``Q`` on ``Order``."""
    rules = [
        rule
        for rule in (_waited_q(now), canceled_shipment_q(), late_parcel_q())
        if rule is not None
    ]
    return reduce(operator.or_, rules) & ~awaiting_online_payment_q()


def has_canceled_shipment(order: Order) -> bool:
    """Whether ``order`` is flagged for its canceled shipment."""
    rule = canceled_shipment_q()
    return (
        rule is not None
        and type(order).objects.filter(rule, pk=order.pk).exists()
    )


def late_parcel(order: Order) -> ParcelOutcome | None:
    """What its carrier says of the parcel of ``order``, when the order is
    flagged for it."""
    itself = type(order).objects.filter(pk=order.pk)
    return next(
        (
            each
            for each in ParcelOutcome
            if each in MAY_STILL_ARRIVE
            and itself.filter(late_parcel_q([each])).exists()
        ),
        None,
    )


def follow_up_reason(order: Order) -> StrPromise | None:
    """Why an order flagged for the days it waited is flagged: not
    shipped yet, or on its way."""
    groups = OrderStatus.get_status_groups()
    if order.status in groups["needs_processing"]:
        return _("Not shipped yet")
    if order.status in groups["in_transit"]:
        return _("In transit")
    return None


def last_carrier_event_at(order: Order) -> datetime | None:
    """When a carrier last reported on the parcel
    (``ShippingCarrierInterface.last_reported_at``)."""
    reports = [
        reported
        for carrier in registered_providers()
        if (shipment := carrier.shipment_for_order(order)) is not None
        and (reported := carrier.last_reported_at(shipment)) is not None
    ]
    return max(reports, default=None)
