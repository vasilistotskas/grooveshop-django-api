from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from parler.models import TranslatedFields

from core.models import (
    SortableModel,
    TimeStampMixinModel,
    TranslatableModel,
    UUIDModel,
)
from tag.managers import TagManager
lazy from tag.models.tagged_item import TaggedItem


class Tag(TranslatableModel, TimeStampMixinModel, SortableModel, UUIDModel):
    id = models.BigAutoField(primary_key=True)
    active = models.BooleanField(_("Active"), default=True)
    translations = TranslatedFields(
        label=models.CharField(
            _("Label"),
            max_length=255,
            blank=True,
            null=True,
        )
    )

    objects: TagManager = TagManager()
    label: str | None
    #: Annotated by ``TagQuerySet.with_usage()`` and ``TagAdmin.get_queryset()``.
    usage_count: int
    taggeditem_set: RelatedManager[TaggedItem]

    class Meta(TypedModelMeta):
        verbose_name = _("Tag")
        verbose_name_plural = _("Tags")
        ordering = ["sort_order", "pk"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            *SortableModel.Meta.indexes,
            BTreeIndex(fields=["active"], name="tag_active_ix"),
            BTreeIndex(fields=["id"], name="tag_id_ix"),
        ]

    def __str__(self):
        tag_label = self.safe_translation_getter(
            "label", any_language=True
        ) or gettext("Unnamed label")
        if self.active:
            return gettext("%(name)s (active)") % {"name": tag_label}
        return gettext("%(name)s (inactive)") % {"name": tag_label}

    def get_usage_count(self):
        """Get the number of times this tag is used; the list annotation
        (``TagQuerySet.with_usage``) when present."""
        if "usage_count" in self.__dict__:
            return self.__dict__["usage_count"]
        return self.taggeditem_set.count()

    def get_content_types(self):
        """Get the content types this tag is used with."""
        content_type_ids = self.taggeditem_set.values_list(
            "content_type_id", flat=True
        ).distinct()
        content_types = ContentType.objects.filter(id__in=content_type_ids)
        return ", ".join([f"{ct.app_label}.{ct.model}" for ct in content_types])
