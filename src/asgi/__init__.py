import os

import django
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import AllowedHostsOriginValidator
from django.urls import path

from asgi.handler import GrooveshopASGIHandler
from asgi.health_check import health_check

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")

django.setup(set_prefix=False)
django_asgi_app = health_check(
    GrooveshopASGIHandler(), "/health/"
)  # Django's ASGI app is less strict than the spec

from core.middleware.channels import TokenAuthMiddlewareStack  # noqa: E402
from notification.consumers import NotificationConsumer  # noqa: E402
from tenant.middleware_ws import TenantWebsocketMiddleware  # noqa: E402

websocket_urlpatterns = [
    path("ws/notifications/", NotificationConsumer.as_asgi())
]

application = ProtocolTypeRouter(
    {
        "http": django_asgi_app,
        "websocket": AllowedHostsOriginValidator(
            TenantWebsocketMiddleware(
                TokenAuthMiddlewareStack(URLRouter(websocket_urlpatterns))
            )
        ),
    }
)

__all__ = ["application"]
