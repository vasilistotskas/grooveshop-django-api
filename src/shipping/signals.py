"""Receivers of the shipping app, connected from ``ShippingConfig.ready``."""

from __future__ import annotations

from django.db.models import ProtectedError, QuerySet
from django.db.models.signals import m2m_changed
from django.dispatch import receiver

from core.cache.invalidation import mark_model_stale
from shipping.models import ShippingZone, ShippingZoneRegion
lazy from shipping.locks import lock_order_and_shipments
lazy from shipping.services import ShippingService

_CHANGES = frozenset({"post_add", "post_remove", "post_clear"})


@receiver(
    m2m_changed,
    sender=ShippingZone.regions.through,
    dispatch_uid="shipping.zone_regions_changed",
)
def zone_regions_changed(sender, instance, action, **kwargs) -> None:
    """A zone's region set changed: purge what renders where the store
    delivers.

    ``zone.regions.add()`` writes its ``ShippingZoneRegion`` rows with
    ``bulk_create``, which sends no ``post_save``, so the surfaces that
    declare ``ShippingZoneRegion`` (``invalidated_by``) are marked here.
    """
    if action in _CHANGES:
        mark_model_stale(ShippingZoneRegion)


def refuse_deleting_a_live_shipment(
    sender, instance, origin=None, **kwargs
) -> None:
    """Refuse to delete a carrier shipment that holds a live voucher or has
    a request in flight (``ShippingService.shipment_has_live_voucher``): the
    order's delivery lock is read from that row, so deleting it would unlock
    the address while the courier still holds the parcel.

    Connected by each carrier app, for its shipment model, to ``pre_delete``:
    a ``delete()`` of the row and a queryset's ``delete()`` (the admin's
    bulk action) are refused. A deletion that reaches the row from its order
    (``origin`` is the order) is not this guard's to judge.
    """
    direct = origin is instance or (
        isinstance(origin, QuerySet) and origin.model is sender
    )
    if not direct:
        return
    # Decide under the locks the mint paths use, the order first and then
    # its shipments, so a claim cannot commit between the check and the
    # DELETE: it waits for this transaction, and finds no shipment.
    lock_order_and_shipments(instance.order_id)
    if ShippingService.shipment_has_live_voucher(instance):
        raise ProtectedError(
            "A shipment with a live voucher or a request in flight cannot be "
            "deleted: it keeps the order's delivery locked. Cancel the "
            "voucher first.",
            {instance},
        )
