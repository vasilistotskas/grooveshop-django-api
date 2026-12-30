"""Receivers of the page builder, connected by ``BuilderConfig.ready``."""

from django.contrib.auth.signals import user_logged_out
from django.dispatch import receiver

from builder import staff_session
from tenant import auth_backends


@receiver(
    user_logged_out, dispatch_uid="builder.end_builder_sessions_on_logout"
)
def end_builder_sessions_on_logout(sender, request, user, **kwargs):
    """A staff member who signs out of the admin leaves no editor open that
    was opened from it."""
    if auth_backends.is_platform_staff_session(request):
        staff_session.end_sessions_opened_from(request.session.session_key)
