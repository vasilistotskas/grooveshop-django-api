import asyncio

from django.core import signals
from django.core.handlers.asgi import ASGIHandler


class GrooveshopASGIHandler(ASGIHandler):
    """Sends ``request_finished`` when a request ends in an error.

    Django sends the signal by closing the response, and ``handle`` does not
    get that far when it raises. The receivers close the request's database
    connection, on the request's own thread and after its view. They are safe
    to run twice, which happens when closing the response is what failed.
    """

    async def handle(self, scope, receive, send):
        try:
            await super().handle(scope, receive, send)
        except Exception, asyncio.CancelledError:
            await signals.request_finished.asend(sender=self.__class__)
            raise
