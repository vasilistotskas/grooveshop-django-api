from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class FormsConfig(AppConfig):
    """The answers to the forms a store makes in the page builder.

    Models and entry points: ``docs/app-map.md``. Read
    ``docs/builder/forms.md``.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "forms"
    verbose_name = _("Form answers")
