"""A request gives its database connection back, however it ends.

Django closes a request's connection in ``request_finished``, which has to
run on the thread that opened it, after the work there.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from django.db import connection, connections
from django.http import HttpResponse
from django.test import TransactionTestCase, override_settings
from django.urls import path

from asgi.handler import GrooveshopASGIHandler

#: How long the middleware's thread gets to reach the event loop with its
#: call to the view. A shorter time can only make the test pass.
CALL_REACHES_THE_LOOP_SECONDS = 0.1


class _Client:
    """Sends a whole request and waits for the answer."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.view_connection = None
        self.request_sent = False

    async def receive(self):
        if not self.request_sent:
            self.request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return await self.next_message()

    async def next_message(self):
        return await self.loop.create_future()

    async def send(self, message) -> None:
        raise NotImplementedError

    def before_the_view(self) -> None:
        """Runs in the middleware, on the request's thread."""

    def in_the_view(self) -> None:
        """Runs in the view, once it has used the database."""


class _ClientThatLeaves(_Client):
    """Leaves between the middleware calling the view and its start."""

    def __init__(self) -> None:
        super().__init__()
        self.loop_is_held = threading.Event()
        self.calling_the_view = threading.Event()

    async def next_message(self):
        # Runs right before the handler cancels the request: the call to the
        # view is then waiting on the loop, and the cancellation overtakes it.
        self.loop.call_soon(self._hold_the_loop)
        return {"type": "http.disconnect"}

    def _hold_the_loop(self) -> None:
        self.loop_is_held.set()
        assert self.calling_the_view.wait(10)
        time.sleep(CALL_REACHES_THE_LOOP_SECONDS)

    def before_the_view(self) -> None:
        assert self.loop_is_held.wait(10)
        self.calling_the_view.set()


class _ClientOfACancelledRequest(_Client):
    def __init__(self) -> None:
        super().__init__()
        self.view_runs = asyncio.Event()
        self.view_may_end = threading.Event()

    def in_the_view(self) -> None:
        self.loop.call_soon_threadsafe(self.view_runs.set)
        assert self.view_may_end.wait(10)


class _ClientThatCannotBeAnswered(_Client):
    async def send(self, message) -> None:
        raise OSError("the answer was not sent")


def _sync_middleware(get_response):
    def middleware(request):
        request.scope["client_under_test"].before_the_view()
        return get_response(request)

    return middleware


def _view(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    client = request.scope["client_under_test"]
    client.view_connection = connections["default"]
    client.in_the_view()
    return HttpResponse()


urlpatterns = [path("view", _view)]


async def _request(client: _Client) -> None:
    await GrooveshopASGIHandler()(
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


@override_settings(
    ROOT_URLCONF=__name__, MIDDLEWARE=[f"{__name__}._sync_middleware"]
)
class RequestFinishesTestCase(TransactionTestCase):
    # Not async tests: Django would run them inside ``async_to_sync``, and the
    # request would borrow the test's thread instead of having its own.

    def test_when_the_client_leaves(self):
        async def run():
            client = _ClientThatLeaves()
            await _request(client)
            return client.view_connection

        view_connection = asyncio.run(run())

        assert view_connection is not None
        assert view_connection.connection is None

    def test_when_the_request_is_cancelled(self):
        async def run():
            client = _ClientOfACancelledRequest()
            request = asyncio.create_task(_request(client))
            await client.view_runs.wait()
            request.cancel()
            # The view ends only after the cancellation has been handled.
            client.loop.call_soon(client.view_may_end.set)
            with pytest.raises(asyncio.CancelledError):
                await request
            return client.view_connection

        view_connection = asyncio.run(run())

        assert view_connection is not None
        assert view_connection.connection is None

    def test_when_the_answer_cannot_be_sent(self):
        async def run():
            client = _ClientThatCannotBeAnswered()
            with pytest.raises(OSError, match="the answer was not sent"):
                await _request(client)
            return client.view_connection

        view_connection = asyncio.run(run())

        assert view_connection is not None
        assert view_connection.connection is None
