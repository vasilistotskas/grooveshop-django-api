"""The one lock order for an order and its carrier shipment.

**The order row first, then the shipment row.** A carrier path that needs
both (it reads the order under the lock, writes it, or inserts a row that
references it) takes them through :func:`lock_with_order` and nowhere
else.

Two transactions that lock the same two rows in opposite orders wait on
each other until PostgreSQL aborts one. The order is the row everything
else already queues on (checkout, payment, cancel, refund), so it goes
first. The other way round was a joined
``select_for_update().select_related("order")``: one statement, which
locks the shipment's row before its order's.

A path that only ever touches the shipment locks the shipment alone, and
must not then write the order in the same transaction. An admin save takes
the order and then its shipments before it reads either
(:func:`lock_order_and_shipments`). An order cancel
holds no shipment lock at all: it commits, and only then asks the courier
(``ShipmentCancellation.cancel_attached_shipment``).
"""

from __future__ import annotations

from django.db.models import ForeignKey, Model, QuerySet

from order.models.order import Order
from shipping.interfaces import shipment_relations


def lock_with_order[ShipmentT: Model](
    shipments: QuerySet[ShipmentT],
) -> ShipmentT:
    """Lock the one shipment of *shipments* and its order, the order first.

    Call inside ``transaction.atomic()``. The shipment model has an
    ``order`` foreign key; ``shipment.order`` of the returned row is the
    locked order. Raises the shipment model's ``DoesNotExist`` when
    *shipments* is empty.

    The order as stored, soft-deleted or not. An order is deleted only once no
    courier has a voucher of it (``Order.delete``), but the courier's report
    on the canceled one, a task queued before and a button of the shipment's
    page can still come; ``Order.ships_nothing`` refuses the last two.
    """

    order_id = shipments.values_list("order_id", flat=True).get()
    order = Order._base_manager.select_for_update().get(pk=order_id)
    shipment = shipments.select_for_update().get()
    order_field = shipment._meta.get_field("order")
    assert isinstance(order_field, ForeignKey)
    # Assigns ``shipment.order``, which also lets the order answer with
    # this shipment without a query.
    order_field.save_form_data(shipment, order)
    return shipment


def lock_order_and_shipments(order_pk: object) -> None:
    """Lock the order and then every carrier shipment of it, as an admin
    save does before it reads either.

    The order first, as everywhere (:func:`lock_with_order`); then the
    shipment rows, so that a save that rewrites a shipment cannot write over
    what a carrier path stamped on it (a claim, a staff check, an orphan
    parcel) since the form read it. ``FOR NO KEY UPDATE``: a tracking event
    inserted beside the shipment is not held up. Call inside
    ``transaction.atomic()``; nothing is locked for an order that does not
    exist.
    """
    locked = Order._base_manager.select_for_update(no_key=True).filter(
        pk=order_pk
    )
    if not list(locked.values_list("pk", flat=True)):
        return
    for relation in shipment_relations():
        shipment_model = Order._meta.get_field(relation).related_model
        assert shipment_model is not None
        list(
            shipment_model._base_manager.select_for_update(no_key=True)
            .filter(order_id=order_pk)
            .values_list("pk", flat=True)
        )
