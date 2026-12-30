from django.db import models
from django.utils.translation import gettext_lazy as _
from knox.settings import CONSTANTS


class LoginToken(models.Model):
    """Which login, an allauth session, an API token was given to: the token
    works only while that session signs its customer in (``core.api.tokens``).

    One session has one token, so the session is the key, and giving it another
    token (a changed email address) replaces the one before in one statement.
    Both ends are plain values: a foreign key would make an ending wait for a
    request that is giving the same session a token, or fail that request.
    A row whose session is gone gives nothing; the nightly clean-up deletes it
    (``core.retention``).
    """

    session_key = models.CharField(
        _("Session key"), max_length=40, primary_key=True, editable=False
    )
    digest = models.CharField(
        _("Token digest"),
        max_length=CONSTANTS.DIGEST_LENGTH,
        unique=True,
        editable=False,
    )

    class Meta:
        verbose_name = _("Login Token")
        verbose_name_plural = _("Login Tokens")

    def __str__(self) -> str:
        return self.digest[:8]
