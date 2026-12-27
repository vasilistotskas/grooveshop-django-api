"""The ACS admins, one module per model group.

Django's admin autodiscovery imports only this package, so it imports the
modules whose ``@admin.register`` decorators fill the registry. The order
does not matter: the admin lists models by name. ``forms``, ``filters`` and
``inlines`` register nothing, so they are not listed here.
"""

from shipping_acs.admin import (  # noqa: F401
    cod_payout,
    logs,
    pickup_list,
    shipment,
    vouchers,
)
