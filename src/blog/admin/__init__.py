"""The blog app's admin: one module per model admin.

Django's admin autodiscovery imports only this package, so it imports the
modules whose ``@admin.register`` decorators fill the registry. The order
does not matter: the admin lists models by name. ``body``, ``quiz`` and ``status``,
which those modules import, register nothing.
"""

from blog.admin import author, category, comment, post, series, tag  # noqa: F401
