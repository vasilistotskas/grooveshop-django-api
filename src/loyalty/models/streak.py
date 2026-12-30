"""One reading record per account, with no reference to a post."""

from django.db import models


class ReadingStreak(models.Model):
    user = models.OneToOneField(
        "user.UserAccount",
        primary_key=True,
        related_name="reading_streak",
        on_delete=models.CASCADE,
    )
    # A customer may choose the badge before their first read.
    last_read = models.DateField(null=True)
    days = models.PositiveIntegerField(default=0)
    grace_used = models.PositiveIntegerField(default=0)
    longest = models.PositiveIntegerField(default=0)
    completed = models.BooleanField(default=False)
    show_badge = models.BooleanField(default=False)

    def __str__(self):
        return str(self.pk)
