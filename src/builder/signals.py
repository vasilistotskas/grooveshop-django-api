"""Receivers of the page builder, connected by ``BuilderConfig.ready``."""

from django.contrib.auth import BACKEND_SESSION_KEY
from django.dispatch import receiver

from builder import staff_session
from core.session_store import session_key_changed
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH


@receiver(session_key_changed, dispatch_uid="builder.follow_session_key")
def follow_session_key(sender, session, former, **kwargs):
    """The admin gives its session a new key in the middle of a sign-in (each
    change of the second factor starts so): its editors go on."""
    if session.get(BACKEND_SESSION_KEY) == PLATFORM_STAFF_BACKEND_PATH:
        staff_session.follow_admin_session(former, session.session_key)
