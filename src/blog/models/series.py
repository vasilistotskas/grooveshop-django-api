from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from parler.models import TranslatedFields

from core.models import TimeStampMixinModel, TranslatableModel, UUIDModel


class BlogSeries(TranslatableModel, TimeStampMixinModel, UUIDModel):
    """Posts meant to be read in order. A post names its series and its
    place in it (``BlogPost.series``, ``BlogPost.series_position``)."""

    id = models.BigAutoField(primary_key=True)
    translations = TranslatedFields(
        name=models.CharField(
            _("Name"), max_length=255, blank=True, default="", db_default=""
        )
    )
    name: str

    class Meta(TypedModelMeta):
        verbose_name = _("Series")
        verbose_name_plural = _("Blog Series")
        ordering = ["-created_at"]
        indexes = [*TimeStampMixinModel.Meta.indexes]

    def __str__(self):
        return self.safe_translation_getter(
            "name", any_language=True
        ) or gettext("Unnamed series")
