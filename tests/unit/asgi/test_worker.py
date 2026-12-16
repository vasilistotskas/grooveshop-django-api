"""The production worker's uvicorn settings, on a real connection."""

from __future__ import annotations

import asyncio
import socket
from contextvars import ContextVar

import uvicorn

from gunicorn_worker import GrooveshopUvicornWorker

_seen: ContextVar[bool] = ContextVar("seen", default=False)


async def _says_whether_its_context_is_new(scope, receive, send) -> None:
    body = b"used" if _seen.get() else b"new"
    _seen.set(True)
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _answers_to(requests: bytes) -> bytes:
    server = uvicorn.Server(
        uvicorn.Config(
            _says_whether_its_context_is_new,
            log_config=None,
            **GrooveshopUvicornWorker.CONFIG_KWARGS,
        )
    )
    with socket.create_server(("127.0.0.1", 0)) as listener:
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        while not server.started:
            await asyncio.sleep(0.01)
        reader, writer = await asyncio.open_connection(*listener.getsockname())
        writer.write(requests)
        answers = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        server.should_exit = True
        await serving
    return answers


def test_two_requests_sent_together_have_a_context_each():
    first = b"GET / HTTP/1.1\r\nHost: shop.example\r\n\r\n"
    last = b"GET / HTTP/1.1\r\nHost: shop.example\r\nConnection: close\r\n\r\n"

    answers = asyncio.run(_answers_to(first + last))

    assert answers.count(b"200 OK") == 2
    assert answers.count(b"new") == 2
