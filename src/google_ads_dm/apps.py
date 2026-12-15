from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class GoogleAdsDmConfig(AppConfig):
    """Google Ads through the Data Manager API: the receiver on a paid order
    and the task that ingests its purchase.

    Models and entry points: ``docs/app-map.md``.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "google_ads_dm"
    verbose_name = _("Google Ads Data Manager")

    def ready(self) -> None:
        from . import checks, signals  # noqa: F401  — register both
