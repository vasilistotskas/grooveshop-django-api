"""``order.signals.order_paid`` → the order's purchase to Google Ads.

The signal every paid order sends, whichever way it was paid: an online
provider's webhook, a courier's cash-on-delivery remittance, staff. Whether
anything is sent is decided in the task (``google_ads_dm.tasks``).
"""

from __future__ import annotations

from typing import Any

from django.dispatch import receiver

from google_ads_dm.tasks import schedule_purchase
from order.signals import order_paid


@receiver(order_paid, dispatch_uid="google_ads_dm.send_purchase")
def _on_order_paid(sender: Any, order: Any, **kwargs: Any) -> None:
    schedule_purchase(order.id)
