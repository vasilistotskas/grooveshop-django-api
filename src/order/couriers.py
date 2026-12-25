"""The couriers whose parcels the storefront can link to, by the name on the
order (``Order.shipping_carrier``, whatever its case)."""

from __future__ import annotations

from shipping.interfaces import (
    get_provider,
    is_registered,
    registered_providers,
)
from shipping.models import ShippingProvider

#: The tracking pages of the couriers staff record by hand, no carrier of
#: ours; a registered carrier names its own (``tracking_url_template``).
OTHER_COURIERS: dict[str, str] = {
    "ELTA": "https://www.elta.gr/en/tracking?code={number}",
    "Speedex": "https://www.speedex.gr/en/track-and-trace/?p_code={number}",
    "DHL": "https://www.dhl.com/en/express/tracking.html?AWB={number}",
    "FedEx": "https://www.fedex.com/fedextrack/?trknbr={number}",
}


def tracking_url(courier: str, number: str) -> str | None:
    """The page where *courier* shows parcel *number*, or ``None`` when we
    know of none."""
    if not (courier and number):
        return None
    name = courier.lower()
    template = (
        get_provider(name).tracking_url_template
        if is_registered(name)
        else {k.lower(): url for k, url in OTHER_COURIERS.items()}.get(name)
    )
    return template.format(number=number) if template else None


def linked_couriers() -> list[tuple[str, str]]:
    """The couriers staff can pick for a parcel whose tracking link is to
    work, as (the name to put on the order, the name to show): the store's
    carriers as each records itself, then the others."""
    ours = [
        carrier.code
        for carrier in registered_providers()
        if carrier.tracking_url_template
    ]
    return [
        *ShippingProvider.objects.filter(code__in=ours)
        .order_by("name")
        .values_list("code", "name"),
        *((name, name) for name in OTHER_COURIERS),
    ]
