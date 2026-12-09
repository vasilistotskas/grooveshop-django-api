"""The tenant app's admin: one module per model admin.

Django's admin autodiscovery imports only this package, so it imports the
modules whose ``@admin.register`` decorators fill the registry. The order
does not matter: the admin lists models by name.
"""

from tenant.admin import (  # noqa: F401
    archive,
    domain,
    membership,
    tenant,
)
