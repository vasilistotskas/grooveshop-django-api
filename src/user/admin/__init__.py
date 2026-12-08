"""The user app's admin: one module per model admin.

Django's admin autodiscovery imports only this package, so it imports the
modules whose ``@admin.register`` decorators fill the registry. The order
does not matter: the admin lists models by name, except that
``platform_user`` imports ``user`` for the ``UserAdmin`` it extends.
"""

from user.admin import (  # noqa: F401
    address,
    data_export,
    group,
    platform_user,
    subscription,
    user,
)
