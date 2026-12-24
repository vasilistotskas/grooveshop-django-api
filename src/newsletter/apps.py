from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class NewsletterConfig(AppConfig):
    """A store's newsletter campaigns: what it writes to a topic's
    subscribers.

    Models and entry points: ``docs/app-map.md``. Read ``docs/newsletter.md``.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "newsletter"
    verbose_name = _("Newsletter")
