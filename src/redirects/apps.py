from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class RedirectsConfig(AppConfig):
    """A store's own redirects from old addresses to new ones.

    Models and entry points: ``docs/app-map.md``. Read ``docs/redirects.md``.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "redirects"
    verbose_name = _("Redirects")
