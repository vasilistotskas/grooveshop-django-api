from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel

FROM_PATH_MAX_LENGTH = 512
TO_PATH_MAX_LENGTH = 2000


class Redirect(TimeStampMixinModel):
    """An old address of a store that leads to a new one.

    The storefront answers it only where it would answer 404, so a redirect
    never hides a live page. Both paths are in the forms of
    ``redirects.paths``, and ``redirects.services`` is the writer that keeps
    the active rows free of loops and chains.
    """

    from_path = models.CharField(
        _("Old address"), max_length=FROM_PATH_MAX_LENGTH, unique=True
    )
    to_path = models.CharField(_("New address"), max_length=TO_PATH_MAX_LENGTH)
    permanent = models.BooleanField(
        _("Permanent"),
        default=True,
        db_default=True,
        help_text=_(
            "Permanent (301) tells search engines the page moved for good. "
            "Switch off for a temporary move (302)."
        ),
    )
    is_active = models.BooleanField(_("Active"), default=True, db_default=True)

    class Meta(TypedModelMeta):
        verbose_name = _("Redirect")
        verbose_name_plural = _("Redirects")
        ordering = ["from_path"]
        indexes = [*TimeStampMixinModel.Meta.indexes]

    def __str__(self) -> str:
        return f"{self.from_path} → {self.to_path}"
