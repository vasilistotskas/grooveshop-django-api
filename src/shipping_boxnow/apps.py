from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class ShippingBoxNowConfig(AppConfig):
    """The BoxNow integration: parcels, lockers, tracking and the webhook.

    Models and entry points: ``docs/app-map.md``. Read
    ``docs/order/shipping-boxnow.md``.
    """

    name = "shipping_boxnow"
    verbose_name = _("BoxNow Shipping")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # Register the BoxNow adapter with the generic shipping
        # registry. Importing the module triggers the
        # @register_provider decorator. Side-effect-only import.
        from django.db.models.signals import pre_delete

        from shipping.signals import refuse_deleting_a_live_shipment
        from shipping_boxnow import carrier  # noqa: F401
        from shipping_boxnow.models import BoxNowShipment

        pre_delete.connect(
            refuse_deleting_a_live_shipment,
            sender=BoxNowShipment,
            dispatch_uid="shipping_boxnow.refuse_deleting_a_live_shipment",
        )
