from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel


class PhotoRemoval(TimeStampMixinModel):
    """A profile photo no account shows any more, still to be removed.

    Written in the transaction that drops the reference (the account is
    deleted, or its photo replaced) and deleted only once the file is gone
    and the caches were told (``user.services.photo_removal``).
    """

    name = models.CharField(
        _("File"), max_length=255, blank=True, default="", db_default=""
    )
    #: When the media service dropped its copies, the file being gone. That
    #: drops every image of the store, so no later run asks it again.
    media_flushed_at = models.DateTimeField(
        _("Media service flushed at"), null=True, blank=True
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Profile photo removal")
        verbose_name_plural = _("Profile photo removals")
        indexes = [*TimeStampMixinModel.Meta.indexes]
        constraints = [
            models.UniqueConstraint(
                fields=["name"], name="photo_removal_name_uniq"
            ),
        ]

    def __str__(self) -> str:
        return self.name
