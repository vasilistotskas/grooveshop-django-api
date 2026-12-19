from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class ShippingAcsConfig(AppConfig):
    """The ACS Courier integration: vouchers, pickup lists, tracking and COD
    payouts.

    Models and entry points: ``docs/app-map.md``. Read
    ``docs/order/shipping-acs.md`` and ``docs/acs-debugging.md``.
    """

    name = "shipping_acs"
    verbose_name = _("ACS Shipping")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # Register the ACS adapter with the generic shipping registry.
        # Side-effect-only import: the @register_provider decorator on
        # AcsCarrier runs at import time.
        from django.db.models.signals import pre_delete

        from shipping.signals import refuse_deleting_a_live_shipment
        from shipping_acs import carrier  # noqa: F401
        from shipping_acs.models import AcsShipment

        pre_delete.connect(
            refuse_deleting_a_live_shipment,
            sender=AcsShipment,
            dispatch_uid="shipping_acs.refuse_deleting_a_live_shipment",
        )
