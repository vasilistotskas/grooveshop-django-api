import asyncio

from django.core import signals
from django.core.handlers.asgi import ASGIHandler


class GrooveshopASGIHandler(ASGIHandler):
    """Sends ``request_finished`` at the end of every request.

    Django sends it when it closes the response, a step ``handle`` does not
    reach when it raises. The receivers release what the request used, on the
    request's own thread.
    """

    async def handle(self, scope, receive, send):
        try:
            await super().handle(scope, receive, send)
        except Exception, asyncio.CancelledError:
            await signals.request_finished.asend(sender=self.__class__)
            raise
