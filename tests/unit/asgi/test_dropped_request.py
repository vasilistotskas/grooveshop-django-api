"""A request whose client hung up gives its database connection back.

Django closes a request's connection in ``request_finished``, which has to
run on the thread that opened it, after the work there. A client can leave
at any moment; the one that lost the connection is between a sync middleware
(every middleware of this project is one) calling the view and the view
starting on the event loop.
"""

from __future__ import annotations

import asyncio
import threading
import time

from django.core.handlers.asgi import ASGIHandler
from django.db import connection, connections
from django.http import HttpResponse
from django.test import TransactionTestCase, override_settings
from django.urls import path

#: How long the middleware's thread gets to reach the event loop with its
#: call to the view. A shorter time can only make the test pass.
CALL_REACHES_THE_LOOP_SECONDS = 0.1


class _Client:
    """Sends a whole request, then leaves just before the view starts."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.loop_is_held = threading.Event()
        self.calling_the_view = threading.Event()
        self.view_connection = None
        self.request_sent = False

    async def receive(self):
        if not self.request_sent:
            self.request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        # Runs right before the handler cancels the request: the call to the
        # view is then waiting on the loop, and the cancellation overtakes it.
        self.loop.call_soon(self._hold_the_loop)
        return {"type": "http.disconnect"}

    def _hold_the_loop(self) -> None:
        self.loop_is_held.set()
        assert self.calling_the_view.wait(10)
        time.sleep(CALL_REACHES_THE_LOOP_SECONDS)

    async def send(self, message) -> None:
        raise AssertionError(f"answered a client that left: {message}")


def _sync_middleware(get_response):
    def middleware(request):
        client = request.scope["client_under_test"]
        assert client.loop_is_held.wait(10)
        client.calling_the_view.set()
        return get_response(request)

    return middleware


def _view(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    request.scope["client_under_test"].view_connection = connections["default"]
    return HttpResponse()


urlpatterns = [path("view", _view)]


@override_settings(
    ROOT_URLCONF=__name__, MIDDLEWARE=[f"{__name__}._sync_middleware"]
)
class DroppedRequestTestCase(TransactionTestCase):
    def test_the_connection_is_given_back(self):
        # Not an async test: Django would run it inside ``async_to_sync``, and
        # the request would borrow the test's thread instead of having its own.
        view_connection = asyncio.run(self._drop_a_request())

        assert view_connection is not None
        assert view_connection.connection is None

    async def _drop_a_request(self):
        client = _Client()
        await ASGIHandler()(
            {
                "type": "http",
                "method": "GET",
                "path": "/view",
                "query_string": b"",
                "headers": [(b"host", b"testserver")],
                "client_under_test": client,
            },
            client.receive,
            client.send,
        )
        return client.view_connection
