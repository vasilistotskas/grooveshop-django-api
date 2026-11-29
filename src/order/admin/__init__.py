"""The order app's admin: one module per model admin.

Django's admin autodiscovery imports only this package, so it imports the
modules in their original registration order and their ``@admin.register``
decorators fill the registry.
"""

# ruff: noqa: I001

from order.admin import (  # noqa: F401
    order,
    order_item,
    order_history,
    order_item_history,
    stock_log,
    invoice,
    retail_credit,
    invoice_counter,
    credit_counter,
    viva_webhook_event,
    expense,
)
