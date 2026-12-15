from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class Ga4MpConfig(AppConfig):
    """Google Analytics 4 Measurement Protocol: the receiver on a paid order
    and the task that posts its ``purchase``.

    Models and entry points: ``docs/app-map.md``.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "ga4_mp"
    verbose_name = _("Google Analytics 4 Measurement Protocol")

    def ready(self) -> None:
        from . import checks, signals  # noqa: F401  — register both
