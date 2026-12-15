"""The order's ``purchase`` to GA4, at the moment the shopper's own tag
reports it.

* ``order.signals.order_paid``: an order placed to be paid online, when the
  provider's webhook confirms it (seconds after checkout), or by staff. An
  order placed offline is ignored here so switching reporting on between
  placement and the courier's remittance cannot send the purchase with the
  remittance time.
* ``order.signals.order_created``: an order placed to be paid offline (cash
  on delivery). The success page reports it when it is placed, and the
  courier's remittance, which sends ``order_paid``, can come days later:
  sent then, the server's copy would carry a far later time than the tag's,
  and Google documents no window for deduplicating the two.

"Placed" is ``Order.placed_offline``: the settlement the order's pay way had
when it was placed, so switching an unpaid online order to bank transfer
changes neither moment, and its confirmed payment still reports the purchase.

Whether anything is sent is decided in the task (``ga4_mp.tasks``).
"""

from __future__ import annotations

from typing import Any

from django.dispatch import receiver

from ga4_mp.tasks import schedule_purchase
from order.signals import order_created, order_paid


@receiver(order_paid, dispatch_uid="ga4_mp.send_purchase")
def _on_order_paid(sender: Any, order: Any, **kwargs: Any) -> None:
    if not order.placed_offline:
        schedule_purchase(order.id)


@receiver(order_created, dispatch_uid="ga4_mp.send_offline_purchase")
def _on_order_created(sender: Any, order: Any, **kwargs: Any) -> None:
    if order.placed_offline:
        schedule_purchase(order.id)
