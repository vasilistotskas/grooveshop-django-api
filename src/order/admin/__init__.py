"""The order app's admin: one module per model admin.

Django's admin autodiscovery imports only this package, so it imports the
modules whose ``@admin.register`` decorators fill the registry. The order
does not matter: the admin lists models by name.
"""

from order.admin import (  # noqa: F401
    credit_counter,
    expense,
    invoice,
    invoice_counter,
    order,
    order_history,
    order_item,
    order_item_history,
    retail_credit,
    stock_log,
    viva_webhook_event,
)
