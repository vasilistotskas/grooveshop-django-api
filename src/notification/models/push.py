from hashlib import sha256

from django.db import models
from django.utils.translation import gettext_lazy as _


def endpoint_digest(endpoint: str) -> str:
    # A browser URL can exceed the B-tree entry limit (about a third of a page).
    return sha256(endpoint.encode()).hexdigest()


class PushSubscription(models.Model):
    account = models.ForeignKey(
        "user.UserAccount",
        on_delete=models.CASCADE,
        verbose_name=_("Account"),
    )
    endpoint = models.TextField(
        _("Push endpoint"), editable=False, serialize=False
    )
    digest = models.CharField(
        _("Endpoint digest"),
        max_length=64,
        unique=True,
        editable=False,
        serialize=False,
    )
    #: The login that added the device: it is sent to only while this session
    #: signs ``account`` in. Whoever holds the key is signed in, so it is
    #: serialised and shown nowhere.
    session_key = models.CharField(
        _("Session key"),
        max_length=40,
        db_index=True,
        editable=False,
        serialize=False,
    )
    p256dh = models.CharField(
        _("Browser public key"),
        max_length=87,
        editable=False,
        serialize=False,
    )
    auth = models.CharField(
        _("Browser authentication secret"),
        max_length=22,
        editable=False,
        serialize=False,
    )
    language = models.CharField(_("Language"), max_length=10)
    family = models.CharField(_("Browser"), max_length=32)
    created = models.DateTimeField(_("Created"), auto_now_add=True)
    subscribed = models.DateTimeField(_("Last subscribed"), auto_now=True)
    last_delivered = models.DateTimeField(_("Last delivered"), null=True)
    #: Annotated by ``web_push.deliver``: the data of the login's session,
    #: None when it has no live one.
    session_data: str | None

    class Meta:
        verbose_name = _("Push subscription")
        verbose_name_plural = _("Push subscriptions")

    def __str__(self):
        return self.family
