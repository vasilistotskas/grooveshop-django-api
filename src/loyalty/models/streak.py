"""One reading record per account, with no reference to a post."""

from django.db import models
from django.db.models.functions import Now
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta


class ReadingStreak(models.Model):
    user = models.OneToOneField(
        "user.UserAccount",
        primary_key=True,
        related_name="reading_streak",
        on_delete=models.CASCADE,
        verbose_name=_("User"),
    )
    # A customer may choose the badge before their first read.
    last_read = models.DateField(_("Last reading date"), null=True)
    days = models.PositiveIntegerField(_("Reading days"), default=0)
    grace_used = models.PositiveIntegerField(_("Grace days used"), default=0)
    longest = models.PositiveIntegerField(
        _("Longest reading streak"), default=0
    )
    completed = models.BooleanField(_("Streak completed"), default=False)
    show_badge = models.BooleanField(_("Show reading badge"), default=False)
    # Moves with every read and every change of the badge's choice, the only
    # two saves of a record; the retention sweep goes by it alone.
    updated_on = models.DateField(
        _("Updated On"), auto_now=True, db_default=Now()
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Reading streak")
        verbose_name_plural = _("Reading streaks")

    def __str__(self):
        return str(self.pk)
