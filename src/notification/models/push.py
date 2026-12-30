from hashlib import sha256

from django.db import models
from django.utils.translation import gettext_lazy as _


def endpoint_digest(endpoint: str) -> str:
    # A browser URL can exceed the B-tree entry limit (about a third of a page).
    return sha256(endpoint.encode()).hexdigest()


class PushSubscription(models.Model):
    account = models.ForeignKey("user.UserAccount", on_delete=models.CASCADE)
    endpoint = models.TextField(editable=False)
    digest = models.CharField(max_length=64, unique=True, editable=False)
    p256dh = models.CharField(max_length=87, editable=False)
    auth = models.CharField(max_length=22, editable=False)
    language = models.CharField(_("Language"), max_length=10)
    family = models.CharField(_("Browser"), max_length=32)
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    subscribed = models.DateTimeField(auto_now=True)
    last_delivered = models.DateTimeField(_("Last delivered"), null=True)

    class Meta:
        verbose_name = _("Push subscription")
        verbose_name_plural = _("Push subscriptions")

    def __str__(self):
        return self.family
