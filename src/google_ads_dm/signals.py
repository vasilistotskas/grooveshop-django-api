"""The order's purchase to Google Ads, at the moment the shopper's own tag
reports the conversion.

* ``order.signals.order_paid``: an order paid online, when the provider's
  webhook confirms it (seconds after checkout), or by staff. Offline orders
  are ignored here so switching reporting on between placement and the
  courier's remittance cannot send the purchase with the remittance time.
* ``order.signals.order_created``: an order paid offline (cash on
  delivery), which the success page reports when it is placed; the
  courier's remittance, which sends ``order_paid``, can come days later
  (the same rule as ``ga4_mp.signals`` and ``meta_capi.signals``).

Whether anything is sent is decided in the task (``google_ads_dm.tasks``).
"""

from __future__ import annotations

from typing import Any

from django.dispatch import receiver

from google_ads_dm.tasks import schedule_purchase
from order.signals import order_created, order_paid


@receiver(order_paid, dispatch_uid="google_ads_dm.send_purchase")
def _on_order_paid(sender: Any, order: Any, **kwargs: Any) -> None:
    pay_way = getattr(order, "pay_way", None)
    if pay_way is None or not pay_way.is_offline_settlement:
        schedule_purchase(order.id)


@receiver(order_created, dispatch_uid="google_ads_dm.send_offline_purchase")
def _on_order_created(sender: Any, order: Any, **kwargs: Any) -> None:
    pay_way = getattr(order, "pay_way", None)
    if pay_way is not None and pay_way.is_offline_settlement:
        schedule_purchase(order.id)
