from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class ReleasesConfig(AppConfig):
    """Live release metadata and bilingual What's New entries.

    Shared app (public schema only). See ``docs/whats-new.md``.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "releases"
    verbose_name = _("Releases")
